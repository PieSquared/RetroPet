import json
import os
import random
import signal
import sys
import time

import numpy as np
from PIL import Image, ImageDraw

FB_DEV = os.environ.get("FB_DEV", "/dev/fb0")
HERE = os.path.dirname(os.path.abspath(__file__))
SHEET = os.path.join(HERE, "sprites.png")
CAL_FILE = os.path.join(HERE, "touch_cal.json")
STATE_FILE = os.path.join(HERE, "pet_state.json")

# Config
BEDTIME, WAKE_TIME = 22, 7  # hours, 24-hour clock
NIGHT_BRIGHTNESS = 0.3  # 0 to 1
NIGHT_TIMEOUT = 60  # seconds before the screen goes off at night
DROP_EVERY = 180   # seconds to lose 1 happiness point (out of 100)
SAD_BELOW = 30
POKES, POKE_WINDOW = 5, 3 # this many taps in this many seconds = angry
BACKLIGHT_PIN = 22
POWER_LED = "/sys/class/leds/PWR/brightness"
MOODS = ["neutral", "happy", "wink", "smug", "sad", "angry", "surprised", "sleepy", "love"]


def fb_attr(name):
    with open(f"/sys/class/graphics/{os.path.basename(FB_DEV)}/{name}") as f:
        return f.read().strip()


def to_rgb565(img):
    r, g, b = np.moveaxis(np.asarray(img.convert("RGB"), dtype=np.uint16), 2, 0)
    return ((r >> 3) << 11 | (g >> 2) << 5 | b >> 3).tobytes()


def load_faces(size):
    """Cut sprites.png into {mood: [frames]}, ready to write to the screen."""
    sheet = Image.open(SHEET).convert("RGBA")
    faces = {}
    for row, mood in enumerate(MOODS[:sheet.height // 60]):
        frames = []
        for col in range(sheet.width // 80):
            cell = sheet.crop((col * 80, row * 60, col * 80 + 80, row * 60 + 60))
            if cell.getchannel("A").getbbox():
                black = Image.new("RGBA", cell.size, "black")
                img = Image.alpha_composite(black, cell).resize(size, Image.NEAREST)
                frames.append(to_rgb565(img))
        if frames:
            faces[mood] = frames
    return faces


class Touch:
    def __init__(self):
        self.dev = None
        self.start = None
        self.x = self.y = 0
        self.samples = []
        self.points = []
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
                    points = self.samples or [(self.x, self.y)]
                    self.points = points
                    x, y = (sorted(v)[len(v) // 2] for v in zip(*points))   # median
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
            d = ImageDraw.Draw(img)
            d.text((W // 2, H // 2), f"Tap the cross ({i + 1}/3)", fill="white", anchor="mm")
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
    try:
        with open(CAL_FILE, "w") as f:
            json.dump(cal, f)
    except OSError as e:
        print("Could not save calibration:", e)
    return cal


def to_screen(cal, axis, raw_x, raw_y):
    """Convert a raw touch reading to a screen x (axis "x") or y (axis "y")."""
    raw = raw_x if cal[axis + "axis"] == "x" else raw_y
    (r0, r1), (p0, p1) = cal[axis + "r"], cal["p" + axis]
    return p0 + (raw - r0) * (p1 - p0) / ((r1 - r0) or 1)


def is_swipe(cal, points, size):
    if len(points) < 5:
        return False
    points = points[1:-1]    # the first and last readings are often noisy
    for axis, length in zip("xy", size):
        values = [to_screen(cal, axis, x, y) for x, y in points]
        if max(values) - min(values) > length * 0.3:
            return True
    return False


def is_night():
    hour = time.localtime().tm_hour
    if BEDTIME > WAKE_TIME:
        return hour >= BEDTIME or hour < WAKE_TIME
    return BEDTIME <= hour < WAKE_TIME


def clock_face(size, happiness):
    img = Image.new("RGB", (80, 60), "black")
    d = ImageDraw.Draw(img)
    d.text((40, 24), time.strftime("%H:%M"), fill="white", anchor="mm")
    d.rectangle((15, 40, 65, 45), outline="white")
    d.rectangle((15, 40, 15 + happiness / 2, 45), fill="magenta")
    return to_rgb565(img.resize(size, Image.NEAREST))


def add_clock(frame, size, text):
    W, H = size
    img = Image.new("RGB", (36, 12), "black")
    ImageDraw.Draw(img).text((18, 6), text, fill="white", anchor="mm")
    img = img.resize((72, 24), Image.NEAREST)
    screen = np.frombuffer(frame, dtype=np.uint16).reshape(H, W).copy()
    left = (W - 72) // 2
    screen[4:28, left:left + 72] = np.frombuffer(to_rgb565(img), dtype=np.uint16).reshape(24, 72)
    return screen.tobytes()


def set_power_led(lit):
    try:
        with open(POWER_LED, "w") as f:
            f.write("1" if lit else "0")
    except OSError as e:
        print("Could not change the red light:", e)


def startup(faces, show):
    """Wake up: asleep, startled, wink, happy."""
    for mood, seconds in [("sleepy", 1.5), ("surprised", 0.8), ("wink", 0.8), ("happy", 1.2)]:
        if mood in faces:
            for i in range(int(seconds * 8)):
                show(faces[mood][i % len(faces[mood])])
                time.sleep(0.125)


def load_happiness():
    try:
        with open(STATE_FILE) as f:
            return max(0, min(100, int(json.load(f)["happiness"])))
    except (OSError, ValueError, KeyError, TypeError):
        return 80


def save_happiness(value):
    try:
        with open(STATE_FILE, "w") as f:
            json.dump({"happiness": value}, f)
    except OSError as e:
        print("Could not save happiness:", e)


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
    touch = Touch()

    backlight = None
    try:
        from gpiozero import PWMLED
        backlight = PWMLED(BACKLIGHT_PIN)
        backlight.on()
    except Exception as e:
        print("No backlight control:", e)

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    happiness = load_happiness()

    try:
        startup(faces, show)

        cal = None
        if touch.dev:
            try:
                if "--calibrate" not in sys.argv:
                    with open(CAL_FILE) as f:
                        cal = json.load(f)
            except (OSError, ValueError):
                pass
            cal = cal or calibrate(touch, (W, H), show)

        start = last_touch = last_drop = last_save = time.monotonic()
        face, shown = "happy", None
        next_change = start + 8
        switched_off = False
        was_on = True
        led_lit = None
        clock_until = 0
        taps = []

        def react(mood, seconds=4):
            nonlocal face, shown, start, next_change
            face, shown, start = mood, None, time.monotonic()
            next_change = start + seconds

        while True:
            now = time.monotonic()
            night = is_night()
            tap = touch.poll()

            if tap:
                held, raw_x, raw_y, _ = tap
                asleep = not was_on
                last_touch = now
                if switched_off or asleep: #Toch wakes it
                    switched_off = False
                    react("surprised", 2)
                elif is_swipe(cal, touch.points, (W, H)):
                    happiness = min(100, happiness + 15)
                    clock_until = 0
                    react("love")
                elif held >= 1:
                    switched_off = True
                else:
                    x = to_screen(cal, "x", raw_x, raw_y)
                    y = to_screen(cal, "y", raw_x, raw_y)
                    taps = [t for t in taps if now - t < POKE_WINDOW] + [now]
                    clock_until = 0
                    if len(taps) >= POKES:
                        happiness = max(0, happiness - 10)
                        taps = []
                        react("angry", 5)
                    elif y < H / 4:               # top: clock
                        clock_until, shown = now + 4, None
                    elif y >= H * 3 / 4:          # bottom: feed
                        happiness = min(100, happiness + 20)
                        react("happy")
                    else:
                        i = moods.index(face)
                        if x < W / 3:
                            react(moods[(i - 1) % len(moods)])
                        elif x >= W * 2 / 3:
                            react(moods[(i + 1) % len(moods)])
                        else:
                            react(random.choice([m for m in moods if m != face] or moods))

            # Happiness only drops during the day
            if now - last_drop >= DROP_EVERY:
                last_drop = now
                if not night:
                    happiness = max(0, happiness - 1)
            if now - last_save >= 300:
                save_happiness(happiness)
                last_save = now

            on = not switched_off and not (night and now - last_touch > NIGHT_TIMEOUT)
            if on != was_on:
                if not on:
                    show(black)
                    clock_until = 0
                elif not tap:                     # morning
                    react("happy")
                shown, was_on = None, on
            if backlight:
                backlight.value = 0 if not on else NIGHT_BRIGHTNESS if night else 1

            lit = on and not night    # red light off while the pet sleeps
            if lit != led_lit:
                set_power_led(lit)
                led_lit = lit

            if on and now >= next_change:
                if night:
                    mood = "sleepy"
                elif happiness < SAD_BELOW:
                    mood = "sad"
                else:
                    mood = random.choice(["neutral", "happy", "wink", "smug", "surprised"])
                react(mood, random.uniform(6, 14))

            if on:
                if now < clock_until:
                    key = ("clock", time.strftime("%H:%M"))
                    if key != shown:
                        show(clock_face((W, H), happiness))
                        shown = key
                else:
                    frame = int((now - start) * 4) % len(faces[face])
                    key = (frame, time.strftime("%H:%M"))
                    if key != shown:
                        show(add_clock(faces[face][frame], (W, H), key[1]))
                        shown = key
            time.sleep(0.05)
    except KeyboardInterrupt:
        pass
    finally:
        save_happiness(happiness)
        set_power_led(True)
        show(black)
        if backlight:
            backlight.off()


if __name__ == "__main__":
    main()
