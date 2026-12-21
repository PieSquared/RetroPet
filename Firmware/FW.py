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
BACKLIGHT_PIN = 22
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


def screen_x(cal, raw_x, raw_y):
    raw = raw_x if cal["xaxis"] == "x" else raw_y
    (r0, r1), (p0, p1) = cal["xr"], cal["px"]
    return p0 + (raw - r0) * (p1 - p0) / ((r1 - r0) or 1)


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

    button = None
    try:
        from gpiozero import Button
        button = Button(17, bounce_time=0.05)
    except Exception as e:
        print("No button:", e)

    backlight = None
    try:
        from gpiozero import LED
        backlight = LED(BACKLIGHT_PIN)
        backlight.on()
    except Exception as e:
        print("No backlight control:", e)

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

    try:
        cal = None
        if touch.dev:
            try:
                if "--calibrate" not in sys.argv:
                    with open(CAL_FILE) as f:
                        cal = json.load(f)
            except (OSError, ValueError):
                pass
            cal = cal or calibrate(touch, (W, H), show)

        on, was_pressed = True, False
        face, shown = moods[0], None
        start = time.monotonic()
        next_change = start + 8

        while True:
            now = time.monotonic()
            new_face = None
            toggle = False

            tap = touch.poll()
            if tap:
                held, raw_x, raw_y, _ = tap
                if held >= 1 or not on:
                    toggle = True
                else:
                    x = screen_x(cal, raw_x, raw_y)
                    i = moods.index(face)
                    if x < W / 3:
                        new_face = moods[(i - 1) % len(moods)]
                    elif x >= W * 2 / 3:
                        new_face = moods[(i + 1) % len(moods)]
                    else:
                        new_face = random.choice([m for m in moods if m != face] or moods)

            pressed = bool(button and button.is_pressed)
            if pressed and not was_pressed:
                toggle = True
            was_pressed = pressed

            if toggle:
                on = not on
                if not on:
                    show(black)
                if backlight:
                    backlight.value = on
                shown, start, next_change = None, now, now + 8
            elif on and not new_face and now >= next_change:
                new_face = random.choice([m for m in moods if m != face] or moods)

            if new_face:
                face, shown, start = new_face, None, now
                next_change = now + random.uniform(6, 14)

            if on:
                frame = int((now - start) * 4) % len(faces[face])
                if frame != shown:
                    show(faces[face][frame])
                    shown = frame
            time.sleep(0.05)
    except KeyboardInterrupt:
        pass
    finally:
        show(black)
        if backlight:
            backlight.off()


if __name__ == "__main__":
    main()
