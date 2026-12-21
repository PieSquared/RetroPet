# Control thingy for pc.
# do pip install pillow psutil

import ctypes, hashlib, json, os, queue, shutil, socket, subprocess, threading, time
import tkinter as tk
import urllib.error, urllib.request
from tkinter import messagebox, ttk

import psutil

PORT = 8765
HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(os.path.expanduser("~"), ".retropet_control.json")
MOODS = ["neutral", "happy", "wink", "smug", "sad", "angry", "surprised", "sleepy", "love"]
STATS_EVERY = 2     # seconds between stats sent to the pet
POLL_EVERY = 3      # seconds between checks on the pet
UPDATE_URL = "https://raw.githubusercontent.com/PieSquared/RetroPet/main/Firmware/FW.py"
LINK_JOBS = ("state", "loaded", "failed")   # errors from these mean we're disconnected


class PetError(Exception):
    pass


class PetAPI:
    def __init__(self, host, token):
        host = host.strip()
        self.base = f"http://{host if ':' in host else f'{host}:{PORT}'}"
        self.token = token.strip()

    def request(self, method, path, body=None, timeout=4):
        req = urllib.request.Request(
            self.base + path, method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"X-Token": self.token, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            try:
                message = json.loads(e.read()).get("error", "")
            except ValueError:
                message = ""
            raise PetError("Wrong token" if e.code == 401 else message or f"Error {e.code}")
        except OSError:
            raise PetError("Can't reach the pet. Is it on and on the same network?")
        except ValueError:
            raise PetError("Unexpected reply. Is that really the pet?")

    def state(self):
        return self.request("GET", "/api/state")

    def settings(self, values):
        return self.request("POST", "/api/settings", values)

    def command(self, cmd, value):
        return self.request("POST", "/api/command", {"cmd": cmd, "value": value})

    def stats(self, values):
        return self.request("POST", "/api/stats", values)


    def update(self, code):
        return self.request("POST", "/api/update", {"code": code}, timeout=60)


class StatsCollector:
    """Reads this PC's stats. Call read() every couple of seconds from one thread."""

    def __init__(self):
        psutil.cpu_percent(None)
        self.net, self.net_time = psutil.net_io_counters(), time.time()
        self.gpu_ok = shutil.which("nvidia-smi") is not None
        self.disk_path = os.path.expanduser("~")

    def gpu(self):
        if not self.gpu_ok:
            return None, None
        try:
            out = subprocess.run(
                ["nvidia-smi", "--query-gpu=utilization.gpu,temperature.gpu",
                 "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=3,
                creationflags=0x08000000 if os.name == "nt" else 0).stdout   # no window flash
            use, temp = out.splitlines()[0].split(",")
            return float(use), float(temp)
        except (OSError, subprocess.SubprocessError, ValueError, IndexError):
            self.gpu_ok = False
            return None, None

    def cpu_temp(self):
        try:
            temps = psutil.sensors_temperatures()
        except (AttributeError, OSError):
            return None
        for name in ("coretemp", "k10temp", "zenpower", "cpu_thermal", "cpu-thermal"):
            if temps.get(name):
                return temps[name][0].current
        return None

    def read(self):
        now, net = time.time(), psutil.net_io_counters()
        span = max(now - self.net_time, 0.001)
        down = max(0, net.bytes_recv - self.net.bytes_recv) / span
        up = max(0, net.bytes_sent - self.net.bytes_sent) / span
        self.net, self.net_time = net, now
        gpu, gpu_temp = self.gpu()
        return {"cpu": psutil.cpu_percent(None), "ram": psutil.virtual_memory().percent,
                "gpu": gpu, "gpu_temp": gpu_temp, "cpu_temp": self.cpu_temp(),
                "disk": psutil.disk_usage(self.disk_path).percent,
                "down": down, "up": up, "name": socket.gethostname().upper()[:12]}


def human_rate(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1000 or unit == "GB":
            return f"{n:.{0 if unit == 'B' else 1}f} {unit}/s"
        n /= 1000


# name, label, kind, low, high
SETTING_GROUPS = [
    ("Sleep", [
        ("night_enabled", "Sleep at night", "check"),
        ("bedtime", "Bedtime (hour, 0-23)", "num", 0, 23),
        ("wake_time", "Wake up (hour, 0-23)", "num", 0, 23),
        ("night_brightness", "Screen brightness while sleepy", "percent"),
        ("night_timeout", "Screen off after (seconds)", "num", 5, 3600),
    ]),
    ("Screen and clock", [
        ("brightness", "Daytime brightness", "percent"),
        ("corner_clock", "Show small clock above the face", "check"),
        ("clock_24h", "24-hour clock", "check"),
    ]),
    ("Behaviour", [
        ("change_min", "Change face at least every (seconds)", "num", 2, 600),
        ("change_max", "Change face at most every (seconds)", "num", 2, 600),
        ("pokes", "Quick taps before it gets angry", "num", 2, 20),
    ]),
    ("PC stats on the pet", [
        ("stats_every", "Pop up stats every (minutes, 0 = never)", "num", 0, 240),
        ("stats_for", "Keep them up for (seconds)", "num", 3, 60),
    ]),
]


def label(parent, text=None, **kw):
    return ttk.Label(parent, text=text, **kw)


def hint(parent, text):
    return label(parent, text, foreground="gray")


def section(parent, title, pady=4):
    box = ttk.LabelFrame(parent, text=title, padding=8)
    box.pack(fill="x", pady=pady)
    return box


def tab(tabs, title):
    page = ttk.Frame(tabs, padding=8)
    tabs.add(page, text=title)
    return page


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("RetroPet Control")
        self.minsize(560, 560)
        self.api = self.latest = None
        self.connected, self.sending, self.updating = False, True, False
        self.notice_until = 0
        self.vars, self.mood_vars, self.previews = {}, {}, {}
        self.results = queue.Queue()
        self.collector = StatsCollector()

        self.config_data = {"host": "raspberrypi.local", "token": ""}
        try:
            with open(CONFIG_FILE) as f:
                self.config_data.update(json.load(f))
        except (OSError, ValueError):
            pass

        self.build()
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.running = True
        threading.Thread(target=self.background, daemon=True).start()
        self.after(100, self.pump)
        self.after(1000, self.refresh_local_stats)
        if self.config_data["token"]:
            self.connect()

    # ---------- layout ----------
    def build(self):
        top = ttk.Frame(self, padding=8)
        top.pack(fill="x")
        self.host = tk.StringVar(value=self.config_data["host"])
        self.token = tk.StringVar(value=self.config_data["token"])
        label(top, "Pet address").grid(row=0, column=0, sticky="w")
        ttk.Entry(top, textvariable=self.host, width=22).grid(row=0, column=1, padx=6)
        label(top, "Token").grid(row=0, column=2, sticky="w")
        ttk.Entry(top, textvariable=self.token, width=16, show="•").grid(row=0, column=3, padx=6)
        ttk.Button(top, text="Connect", command=self.connect).grid(row=0, column=4)
        hint(top, "On the pet, run:  cat ~/retropet/token.txt").grid(
            row=1, column=0, columnspan=5, sticky="w", pady=(4, 0))

        self.status = tk.StringVar(value="Not connected")
        label(self, textvariable=self.status, padding=(8, 0)).pack(fill="x")

        tabs = ttk.Notebook(self)
        tabs.pack(fill="both", expand=True, padx=8, pady=8)
        self.build_settings(tab(tabs, "Settings"))
        self.build_faces(tab(tabs, "Faces and pet"))
        self.build_stats(tab(tabs, "PC stats"))

        bottom = ttk.Frame(self, padding=(8, 0, 8, 8))
        bottom.pack(fill="x")
        ttk.Button(bottom, text="Apply settings", command=self.apply).pack(side="right")
        ttk.Button(bottom, text="Reload from pet", command=self.connect).pack(side="right", padx=6)
        self.update_button = ttk.Button(bottom, text="Update pet...", command=self.update_pet)
        self.update_button.pack(side="left")

    def build_settings(self, page):
        for title, fields in SETTING_GROUPS:
            box = section(page, title)
            box.columnconfigure(0, weight=1)
            for row, field in enumerate(fields):
                key, text, kind = field[:3]
                var = tk.BooleanVar() if kind == "check" else tk.IntVar()
                self.vars[key] = (var, field)
                if kind == "check":
                    ttk.Checkbutton(box, text=text, variable=var).grid(
                        row=row, column=0, columnspan=2, sticky="w")
                    continue
                label(box, text).grid(row=row, column=0, sticky="w")
                if kind == "percent":
                    ttk.Scale(box, from_=5, to=100, variable=var, length=160,
                              command=lambda v, var=var: var.set(round(float(v)))
                              ).grid(row=row, column=1)
                    label(box, textvariable=var, width=4).grid(row=row, column=2)
                else:
                    ttk.Spinbox(box, from_=field[3], to=field[4], textvariable=var,
                                width=6).grid(row=row, column=1, sticky="e")

    def build_faces(self, page):
        box = section(page, "Show a face now")
        try:
            from PIL import Image, ImageTk
            sheet = Image.open(os.path.join(HERE, "sprites.png")).convert("RGBA")
            for row, mood in enumerate(MOODS[:sheet.height // 60]):
                cell = Image.alpha_composite(Image.new("RGBA", (80, 60), "black"),
                                             sheet.crop((0, row * 60, 80, row * 60 + 60)))
                self.previews[mood] = ImageTk.PhotoImage(cell)
        except Exception:
            pass
        for i, mood in enumerate(MOODS):
            ttk.Button(box, text=mood, image=self.previews.get(mood), compound="top",
                       command=lambda m=mood: self.send("mood", m)).grid(
                row=i // 3, column=i % 3, padx=3, pady=3, sticky="ew")
            box.columnconfigure(i % 3, weight=1)

        box = section(page, "Faces it picks by itself")
        for i, mood in enumerate(MOODS):
            var = self.mood_vars[mood] = tk.BooleanVar()
            ttk.Checkbutton(box, text=mood, variable=var).grid(
                row=i // 5, column=i % 5, sticky="w", padx=4)
        hint(box, "Angry and sleepy happen on their own. Sad is off by default."
             ).grid(row=2, column=0, columnspan=5, sticky="w", pady=(4, 0))

        box = section(page, "Pet")
        buttons = [
            ("Screen on", lambda: self.send("screen", "on")),
            ("Screen off", lambda: self.send("screen", "off")),
            ("Show clock", lambda: self.send("clock", 8)),
        ]
        for column, (text, action) in enumerate(buttons):
            ttk.Button(box, text=text, command=action).grid(row=0, column=column, padx=3)

    def build_stats(self, page):
        self.send_stats = tk.BooleanVar(value=True)
        ttk.Checkbutton(page, text="Send this PC's stats to the pet while this app is open",
                        variable=self.send_stats).pack(anchor="w")
        hint(page, "Tap the top of the pet twice to see the clock, then the stats.").pack(anchor="w")

        box = section(page, "This PC right now", pady=10)
        box.columnconfigure(1, weight=1)
        self.bars = {}
        for row, (key, name) in enumerate(
                (("cpu", "CPU"), ("ram", "RAM"), ("gpu", "GPU"), ("disk", "Disk"))):
            var, text = self.bars[key] = tk.DoubleVar(), tk.StringVar(value="-")
            label(box, name, width=6).grid(row=row, column=0, sticky="w")
            ttk.Progressbar(box, variable=var, maximum=100).grid(
                row=row, column=1, sticky="ew", padx=6, pady=3)
            label(box, textvariable=text, width=7).grid(row=row, column=2)
        self.stats_text = tk.StringVar()
        label(box, textvariable=self.stats_text).grid(
            row=4, column=0, columnspan=3, sticky="w", pady=(6, 0))
        hint(page, "GPU needs an NVIDIA card. CPU temperature is not available on most Windows PCs."
             ).pack(anchor="w")

    # ---------- talking to the pet ----------
    def connect(self):
        self.api = PetAPI(self.host.get(), self.token.get())
        self.config_data = {"host": self.host.get().strip(), "token": self.token.get().strip()}
        try:
            with open(CONFIG_FILE, "w") as f:
                json.dump(self.config_data, f)
        except OSError:
            pass
        self.status.set("Connecting...")
        self.run(self.api.state, then="loaded")

    def run(self, fn, *args, then=None):
        def job():
            try:
                self.results.put((then, fn(*args), None))
            except PetError as e:
                self.results.put((then, None, str(e)))
        threading.Thread(target=job, daemon=True).start()

    def ready(self):
        if not self.api:
            self.status.set("Connect to the pet first")
        return self.api is not None

    def send(self, cmd, value):
        if self.ready():
            self.run(self.api.command, cmd, value, then="command")

    def update_pet(self):
        if not self.ready():
            return
        if "YOUR-" in UPDATE_URL:
            self.status.set("Set UPDATE_URL at the top of this file first")
            return
        if not messagebox.askyesno("Update pet", "Install the latest version from GitHub?"):
            return
        self.updating = True
        self.update_button.state(["disabled"])
        self.status.set("Checking GitHub. Leave the pet switched on...")
        threading.Thread(target=self.do_update, args=(self.api,), daemon=True).start()

    def do_update(self, api):
        """Runs in its own thread: download, send to the pet, then wait for it to come back."""
        message = "The pet did not come back. Check it over SSH."
        try:
            with urllib.request.urlopen(UPDATE_URL, timeout=20) as r:
                data = r.read()
            code = data.decode()
            wanted = hashlib.sha256(data).hexdigest()[:8]
            if api.state().get("version") == wanted:
                message = "The pet is already up to date"
            else:
                api.update(code)
                deadline = time.time() + 90
                time.sleep(5)
                while time.time() < deadline:
                    try:
                        if api.state().get("version") == wanted:
                            message = "Update installed"
                            break
                        message = "The pet is still running the old version"
                    except PetError:
                        pass
                    time.sleep(3)
        except PetError as e:
            message = f"Update failed: {e}"
        except (OSError, ValueError) as e:
            message = f"Couldn't download from GitHub: {e}"
        self.results.put(("updated", message, None))

    def collect(self):
        values = {}
        for key, (var, field) in self.vars.items():
            try:
                value = var.get()
            except tk.TclError:
                raise PetError(f"'{field[1]}' needs a number")
            if field[2] == "percent":
                value = value / 100
            values[key] = value
        values["idle_moods"] = [m for m, v in self.mood_vars.items() if v.get()]
        return values

    def apply(self):
        if not self.ready():
            return
        try:
            self.run(self.api.settings, self.collect(), then="applied")
        except PetError as e:
            self.status.set(str(e))

    def fill(self, settings):
        for key, (var, field) in self.vars.items():
            value = settings[key]
            if field[2] == "percent":
                value = round(value * 100)
            var.set(value)
        for mood, var in self.mood_vars.items():
            var.set(mood in settings["idle_moods"])

    def background(self):
        last_poll = last_stats = 0
        while self.running:
            now, api = time.time(), self.api
            if now - last_stats >= STATS_EVERY:
                last_stats = now
                try:
                    self.latest = self.collector.read()
                    if api and self.connected and self.sending:
                        api.stats(self.latest)
                except PetError as e:
                    self.results.put(("failed", None, str(e)))
                except Exception as e:      # never let the stats thread die
                    print("Stats error:", e)
            if api and now - last_poll >= POLL_EVERY:
                last_poll = now
                try:
                    self.results.put(("state", api.state(), None))
                except PetError as e:
                    self.results.put(("state", None, str(e)))
            time.sleep(0.2)

    # ---------- updating the window ----------
    def pump(self):
        try:
            while True:
                then, result, error = self.results.get_nowait()
                if then == "updated":
                    self.updating = False
                    self.update_button.state(["!disabled"])
                    self.status.set(result)
                    self.notice_until = time.time() + 10
                elif self.updating:
                    continue    # the pet is restarting, so ignore connection noise
                elif error and then in LINK_JOBS:
                    self.connected = False
                    self.status.set(f"Not connected: {error}")
                elif error:
                    self.status.set(error)
                    self.notice_until = time.time() + 5
                elif then in ("loaded", "state"):
                    self.connected = True
                    if then == "loaded":
                        self.fill(result["settings"])
                    self.show_state(result)
                elif then == "applied":
                    self.fill(result["settings"])
                    self.status.set("Settings applied")
                    self.notice_until = time.time() + 4
        except queue.Empty:
            pass
        self.after(100, self.pump)

    def show_state(self, state):
        if time.time() < self.notice_until:
            return
        screen = "on" if state.get("screen_on") else "off"
        pc = "receiving your stats" if state.get("pc_connected") else "no stats yet"
        self.status.set(f"Connected. Face: {state.get('face')}, screen {screen}, {pc}.")

    def refresh_local_stats(self):
        self.sending = self.send_stats.get()
        if s := self.latest:
            for key, (var, text) in self.bars.items():
                value = s[key]
                var.set(value or 0)
                text.set("-" if value is None else f"{value:.0f}%")
            temps = [f"{n} {s[k]:.0f}°C" for n, k in (("CPU", "cpu_temp"), ("GPU", "gpu_temp"))
                     if s[k] is not None]
            rates = f"Down {human_rate(s['down'])}   Up {human_rate(s['up'])}"
            self.stats_text.set("   ".join(temps + [rates]))
        self.after(1000, self.refresh_local_stats)

    def close(self):
        self.running = False
        self.destroy()


if __name__ == "__main__":
    if os.name == "nt":
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (AttributeError, OSError):
            pass
    App().mainloop()
