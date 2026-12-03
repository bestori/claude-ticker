"""
Claude Ticker - Windows system tray app (pystray + pywebview)

Tray icon shows:  Claude  S:37%  W:26%  |  13m
Left-click → floating popup with graphical arc rings (bottom-right, above taskbar).
Simple View: renders session-remaining % directly into the tray icon image.
"""

import ctypes
import json
import threading
import time
import webbrowser
from datetime import datetime

import pystray
import webview
from PIL import Image, ImageDraw, ImageFont

import version
from scraper import fetch_usage, session_minutes_remaining, weekly_reset_local_str
from ui_shared import HTML, _fmt, _title

BASE_W, BASE_H = 320, 300


def _pressure_color(pct_used: float) -> str:
    if pct_used < 60:
        return "#34C759"
    if pct_used < 85:
        return "#FF9500"
    return "#FF3B30"


_ICON_SIZE = 256  # large source → Windows downsamples with better antialiasing


def _load_font(size: int) -> ImageFont.ImageFont:
    # Segoe UI Bold is Windows' native UI font — ClearType-tuned, best at small sizes.
    for path in (
        r"C:\Windows\Fonts\segoeuib.ttf",
        r"C:\Windows\Fonts\segoeui.ttf",
        r"C:\Windows\Fonts\arialbd.ttf",
        r"C:\Windows\Fonts\arial.ttf",
        "segoeuib.ttf",
        "arialbd.ttf",
    ):
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            pass
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _fit_font(label: str, max_px: int) -> ImageFont.ImageFont:
    """Binary-search for largest font size where label fits within max_px square."""
    lo, hi = 10, max_px
    best = _load_font(lo)
    while lo <= hi:
        mid = (lo + hi) // 2
        font = _load_font(mid)
        try:
            bb = font.getbbox(label)
            w, h = bb[2] - bb[0], bb[3] - bb[1]
        except AttributeError:
            w, h = font.getsize(label)
        if w <= max_px and h <= max_px:
            best = font
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def _make_tray_image(text: str | None = None, fg: str = "#ffffff") -> Image.Image:
    S = _ICON_SIZE
    pad = S // 12  # small inset so glyphs clear rounded corners
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([0, 0, S - 1, S - 1], radius=S // 8, fill="#000000")
    label = text.rstrip("%") if text is not None else "C"
    color = fg if text is not None else "#cc785c"
    font = _fit_font(label, S - pad * 2)
    d.text((S // 2, S // 2), label, fill=color, font=font, anchor="mm")
    return img


def _screen_pos(w: int, h: int) -> tuple:
    """Bottom-right corner of the screen, above the Windows taskbar."""
    user32 = ctypes.windll.user32
    sw = user32.GetSystemMetrics(0)
    sh = user32.GetSystemMetrics(1)
    return sw - w - 12, sh - h - 52


class _Api:
    """Exposed to JavaScript as window.pywebview.api"""

    def __init__(self, app: "App"):
        self._app = app

    def refresh(self):
        threading.Thread(target=self._app._fetch, daemon=True).start()

    def quit(self):
        self._app._stop()

    def scale(self, val=1.0):
        self._app._apply_scale(float(val))

    def login(self):
        webbrowser.open("https://claude.ai")

    def laptop(self, val=0):
        # ponytail: the popup "Laptop" switch drives the existing Simple View
        # flag; not persisted on Windows, same as the tray menu toggle.
        self._app._simple_view = str(val) == "1"
        self._app._update_icon()


class App:
    def __init__(self):
        self._lock = threading.Lock()
        self._window = None
        self._icon = None
        self._visible = False
        self._ready = False
        self._pending = None
        self._scale = 1.0
        self._base_h = BASE_H  # +95 when the Fable card shows
        self._simple_view = True
        self._last_session_used = None  # pct_used (0-100) for icon refresh

    def _toggle(self, *_):
        if self._window is None:
            return
        if self._visible:
            self._window.hide()
            self._visible = False
        else:
            x, y = _screen_pos(
                int(BASE_W * self._scale), int(self._base_h * self._scale)
            )
            self._window.move(x, y)
            self._window.show()
            self._visible = True

    def _stop(self, *_):
        self._window.destroy()
        self._icon.stop()

    def _on_loaded(self):
        self._ready = True
        self._window.evaluate_js(f"setLaptopUI({json.dumps(self._simple_view)});")
        if self._pending is not None:
            self._window.evaluate_js(f"updateUsage({json.dumps(self._pending)});")
            self._pending = None

    def _update_icon(self):
        if self._simple_view and self._last_session_used is not None:
            rem = round(100 - self._last_session_used)
            fg = _pressure_color(self._last_session_used)
            self._icon.icon = _make_tray_image(text=f"{rem}%", fg=fg)
        else:
            self._icon.icon = _make_tray_image()

    def _fetch(self):
        if not self._lock.acquire(blocking=False):
            return
        try:
            d = fetch_usage()
            mins = session_minutes_remaining(d)
            wstr = weekly_reset_local_str(d)
            cd = _fmt(mins)
            s_rem = 100.0 - d.session_pct_used
            w_rem = 100.0 - d.weekly_pct_used

            f_rem = None if d.fable_pct_used is None else 100.0 - d.fable_pct_used

            self._last_session_used = d.session_pct_used
            title = _title(s_rem, w_rem, cd, f_rem=f_rem)
            payload = {
                "session_pct_used": d.session_pct_used,
                "weekly_pct_used": d.weekly_pct_used,
                "fable_pct_used": d.fable_pct_used,
                "session_countdown": cd,
                "weekly_resets_str": wstr or "-",
                "updated_at": datetime.now().strftime("%H:%M:%S"),
            }
            self._icon.title = title
            self._update_icon()
            base_h = BASE_H + (95 if d.fable_pct_used is not None else 0)
            if base_h != self._base_h:
                self._base_h = base_h
                self._apply_scale(self._scale)
            if self._ready:
                self._window.evaluate_js(f"updateUsage({json.dumps(payload)});")
            else:
                self._pending = payload
        except Exception as exc:
            msg = str(exc)
            self._icon.title = "Claude ⚠"
            if self._ready:
                # _timer sleeps 120s after each fetch, so the next retry is ~120s out
                self._window.evaluate_js(f"showError({json.dumps(msg)}, 120);")
        finally:
            self._lock.release()

    def _apply_scale(self, scale: float):
        self._scale = scale
        w, h = int(BASE_W * scale), int(self._base_h * scale)
        self._window.resize(w, h)
        if self._visible:
            x, y = _screen_pos(w, h)
            self._window.move(x, y)

    def _toggle_simple_view(self, icon, item):
        self._simple_view = not self._simple_view
        self._update_icon()
        if self._ready:
            self._window.evaluate_js(f"setLaptopUI({json.dumps(self._simple_view)});")

    def _check_updates(self, *_):
        def _run():
            latest, url = version.check_for_updates()
            if latest:
                old_title = self._icon.title
                self._icon.title = f"Update available: v{latest} — opening browser…"
                webbrowser.open(url)
                time.sleep(5)
                self._icon.title = old_title
            else:
                old_title = self._icon.title
                self._icon.title = f"Up to date (v{version.__version__})"
                webbrowser.open(version.RELEASES_URL)
                time.sleep(4)
                self._icon.title = old_title

        threading.Thread(target=_run, daemon=True).start()

    def _timer(self):
        while True:
            time.sleep(120)
            self._fetch()

    def run(self):
        self._icon = pystray.Icon(
            "ClaudeTicker",
            _make_tray_image(),
            title="Claude …",
            menu=pystray.Menu(
                pystray.MenuItem("Show / Hide", self._toggle, default=True),
                pystray.MenuItem(
                    "Simple View (session % in icon)",
                    self._toggle_simple_view,
                    checked=lambda item: self._simple_view,
                ),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("Check for Updates…", self._check_updates),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("Quit", self._stop),
            ),
        )

        self._window = webview.create_window(
            "Claude Usage",
            html=HTML,
            js_api=_Api(self),
            width=BASE_W,
            height=BASE_H,
            resizable=False,
            on_top=True,
            hidden=True,
            frameless=True,
        )
        self._window.events.loaded += self._on_loaded

        threading.Thread(target=self._fetch, daemon=True).start()
        threading.Thread(target=self._timer, daemon=True).start()

        self._icon.run_detached()
        webview.start()  # blocks main thread until all windows destroyed


if __name__ == "__main__":
    App().run()
