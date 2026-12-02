import ctypes
import json
import os
import queue
import re
import shutil
import tempfile
import threading
import time
import tkinter as tk
import uuid
from tkinter import ttk
from urllib.parse import urlparse

os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")

import imageio_ffmpeg  # noqa: E402
import pygame  # noqa: E402
import yt_dlp  # noqa: E402
from PIL import Image, ImageDraw, ImageEnhance, ImageTk  # noqa: E402


APP_NAME = "JMusicPlayer"
VERSION = "v2.0.3"
ASSET_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "asset")

TEMP_PREFIX = "music_player_"
STALE_TEMP_SECONDS = 24 * 60 * 60
SETTINGS_SAVE_DELAY_MS = 500
MIN_TRACK_LIMIT = 50
MAX_TRACK_LIMIT = 300
TRACK_LIMIT_STEP = 50
RESTART_THRESHOLD_SECONDS = 3
PLACEHOLDER = "Paste a YouTube video or playlist link"
UNAVAILABLE_MESSAGE = "This video is unavailable (private, deleted or region-locked)."
SETTINGS_READ_ERROR = "Could not read saved volume settings; using system volume"

BACKGROUND = "#100e0d"
SURFACE = "#1a1715"
SURFACE_HIGH = "#25211e"
SURFACE_HOVER = "#2f2a26"
SELECTED = "#33231b"
TEXT = "#f5efe9"
MUTED = "#a1968e"
SUBTLE = "#6e655e"
ACCENT = "#ff6a3d"
ACCENT_HOVER = "#ff845c"
ACCENT_PRESSED = "#e85a30"
ACCENT_TEXT = "#1f130d"
TRACK = "#3b3531"

FONT = "Segoe UI"
FONT_SEMIBOLD = "Segoe UI Semibold"


# ---------------------------------------------------------------- helpers ---

def asset_path(name):
    return os.path.join(ASSET_DIR, name)


def is_youtube_url(url):
    host = (urlparse(url).hostname or "").lower()
    return host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com")


def format_time(seconds):
    if seconds is None or seconds < 0:
        return ""
    seconds = int(seconds)
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes}:{seconds:02d}"


def friendly_error(error, limit=80):
    text = re.sub(r"\x1b\[[0-9;]*m", "", str(error)).strip()
    text = re.sub(r"^ERROR:\s*", "", text)
    text = re.sub(r"^\[[^\]]+\]\s*[\w-]+:\s*", "", text)
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text or "Unknown error"


def parse_settings(settings):
    if not isinstance(settings, dict):
        return {}, SETTINGS_READ_ERROR
    settings = dict(settings)
    volume = settings.get("volume")
    if isinstance(volume, (int, float)) and not isinstance(volume, bool):
        settings["volume"] = min(1.0, max(0.0, float(volume)))
    else:
        settings.pop("volume", None)
    settings["muted"] = bool(settings.get("muted", False))
    return settings, None


def load_settings(path):
    try:
        with open(path, encoding="utf-8") as settings_file:
            settings = json.load(settings_file)
    except FileNotFoundError:
        return {}, None
    except (OSError, ValueError):
        return {}, SETTINGS_READ_ERROR
    return parse_settings(settings)


def save_settings(path, settings):
    """Atomically write settings. Returns an error message or None."""
    settings_dir = os.path.dirname(path)
    temporary_path = None
    try:
        os.makedirs(settings_dir, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=settings_dir,
            prefix="settings-", suffix=".tmp", delete=False,
        ) as settings_file:
            temporary_path = settings_file.name
            json.dump(settings, settings_file)
        os.replace(temporary_path, path)
        return None
    except OSError as error:
        return f"Could not save volume settings: {error}"
    finally:
        if temporary_path and os.path.exists(temporary_path):
            os.remove(temporary_path)


def default_settings_path():
    config_dir = os.environ.get("LOCALAPPDATA")
    if not config_dir:
        config_dir = os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(config_dir, APP_NAME, "settings.json")


def extract_queue_items(info):
    """Turn yt-dlp link info (a video or a flat playlist) into queue items."""
    if not info:
        raise ValueError(UNAVAILABLE_MESSAGE)
    entries = info.get("entries")
    if entries is None:
        entries = [info]
    items = []
    for entry in entries:
        if not entry:
            continue
        item_url = entry.get("webpage_url") or entry.get("url")
        if not item_url or not item_url.startswith(("http://", "https://")):
            video_id = entry.get("id") or item_url
            if video_id:
                item_url = f"https://www.youtube.com/watch?v={video_id}"
        if item_url:
            items.append({
                "url": item_url,
                "title": entry.get("title") or "Adding track…",
                "duration": entry.get("duration"),
            })
    if not items:
        raise ValueError("No available tracks were found at this link.")
    return items


def cleanup_stale_temp_dirs(temp_root=None, max_age=STALE_TEMP_SECONDS, now=None):
    """Remove download folders left behind by sessions that did not exit cleanly."""
    temp_root = temp_root or tempfile.gettempdir()
    now = time.time() if now is None else now
    removed = 0
    try:
        names = os.listdir(temp_root)
    except OSError:
        return removed
    for name in names:
        if not name.startswith(TEMP_PREFIX):
            continue
        path = os.path.join(temp_root, name)
        try:
            if os.path.isdir(path) and now - os.path.getmtime(path) > max_age:
                shutil.rmtree(path, ignore_errors=True)
                removed += 1
        except OSError:
            continue
    return removed


def _read_windows_system_volume():
    if os.name != "nt":
        return None

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", ctypes.c_uint32),
            ("Data2", ctypes.c_uint16),
            ("Data3", ctypes.c_uint16),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    def guid(value):
        parsed = uuid.UUID(value)
        return GUID(
            parsed.time_low,
            parsed.time_mid,
            parsed.time_hi_version,
            (ctypes.c_ubyte * 8).from_buffer_copy(parsed.bytes[8:]),
        )

    def method(interface, index, result_type, argument_types):
        vtable = ctypes.cast(
            interface, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))
        ).contents
        return ctypes.WINFUNCTYPE(
            result_type, ctypes.c_void_p, *argument_types
        )(vtable[index])

    ole32 = ctypes.OleDLL("ole32")
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    ole32.CoInitializeEx.restype = ctypes.c_long
    ole32.CoUninitialize.argtypes = []
    ole32.CoCreateInstance.argtypes = [
        ctypes.POINTER(GUID),
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(GUID),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    ole32.CoCreateInstance.restype = ctypes.c_long

    enumerator = ctypes.c_void_p()
    device = ctypes.c_void_p()
    endpoint = ctypes.c_void_p()
    initialized = ole32.CoInitializeEx(None, 0) >= 0
    try:
        result = ole32.CoCreateInstance(
            ctypes.byref(guid("BCDE0395-E52F-467C-8E3D-C4579291692E")),
            None,
            1,
            ctypes.byref(guid("A95664D2-9614-4F35-A746-DE8DB63617E6")),
            ctypes.byref(enumerator),
        )
        if result < 0:
            return None

        result = method(
            enumerator, 4, ctypes.c_long,
            [ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)],
        )(enumerator, 0, 0, ctypes.byref(device))
        if result < 0:
            return None

        result = method(
            device, 3, ctypes.c_long,
            [ctypes.POINTER(GUID), ctypes.c_uint32, ctypes.c_void_p,
             ctypes.POINTER(ctypes.c_void_p)],
        )(
            device,
            ctypes.byref(guid("5CDF2C82-841E-4546-9722-0CF74078229A")),
            1,
            None,
            ctypes.byref(endpoint),
        )
        if result < 0:
            return None

        volume = ctypes.c_float()
        result = method(
            endpoint, 9, ctypes.c_long, [ctypes.POINTER(ctypes.c_float)]
        )(endpoint, ctypes.byref(volume))
        if result < 0:
            return None
        return min(1.0, max(0.0, volume.value))
    finally:
        for interface in (endpoint, device, enumerator):
            if interface:
                method(interface, 2, ctypes.c_ulong, [])(interface)
        if initialized:
            ole32.CoUninitialize()


def use_dark_title_bar(window):
    """Ask Windows 10 (20H1+) / 11 to draw the window's title bar dark."""
    if os.name != "nt":
        return
    try:
        window.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(window.winfo_id())
        enabled = ctypes.c_int(1)
        for attribute in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE (new, old)
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, attribute, ctypes.byref(enabled), ctypes.sizeof(enabled)
            ) == 0:
                break
    except (AttributeError, OSError):
        pass


# ----------------------------------------------------------- image helpers ---

def rounded_rect_image(width, height, radius, fill, scale=3):
    """An anti-aliased rounded rectangle, drawn large and scaled down."""
    image = Image.new("RGBA", (width * scale, height * scale), (0, 0, 0, 0))
    ImageDraw.Draw(image).rounded_rectangle(
        (0, 0, width * scale - 1, height * scale - 1),
        radius=radius * scale,
        fill=fill,
    )
    return image.resize((width, height), Image.LANCZOS)


def circle_image(diameter, fill, scale=4):
    image = Image.new("RGBA", (diameter * scale, diameter * scale), (0, 0, 0, 0))
    ImageDraw.Draw(image).ellipse(
        (0, 0, diameter * scale - 1, diameter * scale - 1), fill=fill
    )
    return image.resize((diameter, diameter), Image.LANCZOS)


def icon_image(name, size, brightness=1.0, opacity=1.0):
    image = Image.open(asset_path(name)).convert("RGBA")
    image = image.resize((size, size), Image.LANCZOS)
    red, green, blue, alpha = image.split()
    rgb = Image.merge("RGB", (red, green, blue))
    if brightness != 1.0:
        rgb = ImageEnhance.Brightness(rgb).enhance(brightness)
    if opacity != 1.0:
        alpha = alpha.point(lambda value: int(value * opacity))
    image = Image.merge("RGBA", (*rgb.split(), alpha))
    return image


# ----------------------------------------------------------------- widgets ---

class RoundedPanel(tk.Canvas):
    """A card with anti-aliased rounded corners. Put children in `.body`."""

    def __init__(self, parent, fill, radius=14, padding=(16, 14), auto_height=False):
        super().__init__(
            parent, bg=parent.cget("bg"), highlightthickness=0, borderwidth=0,
            height=1,
        )
        self.fill = fill
        self.radius = radius
        self.padx, self.pady = padding
        self.auto_height = auto_height
        self._photo = None
        self._size = None
        self._image_item = self.create_image(0, 0, anchor="nw")
        self.body = tk.Frame(self, bg=fill)
        self._window = self.create_window(
            self.padx, self.pady, window=self.body, anchor="nw"
        )
        self.bind("<Configure>", self._on_resize)
        if auto_height:
            self.body.bind("<Configure>", self._fit_height, add="+")
            self.after_idle(self._fit_height)

    def _fit_height(self, _event=None):
        height = self.body.winfo_reqheight() + 2 * self.pady
        if int(self.cget("height")) != height:
            self.configure(height=height)

    def _on_resize(self, event):
        width, height = event.width, event.height
        options = {"width": max(1, width - 2 * self.padx)}
        if not self.auto_height:
            options["height"] = max(1, height - 2 * self.pady)
        self.itemconfigure(self._window, **options)
        if (width, height) != self._size and width > 2 and height > 2:
            self._size = (width, height)
            self._photo = ImageTk.PhotoImage(
                rounded_rect_image(width, height, self.radius, self.fill)
            )
            self.itemconfigure(self._image_item, image=self._photo)


class PillButton(tk.Label):
    """A rounded text button with hover and pressed states."""

    def __init__(self, parent, text, command, width, height, fill, hover, pressed,
                 fg, font=(FONT_SEMIBOLD, 10), radius=None, disabled_fill=None,
                 disabled_fg=SUBTLE):
        radius = height // 2 if radius is None else radius
        disabled_fill = disabled_fill or fill
        self._images = {
            state: ImageTk.PhotoImage(rounded_rect_image(width, height, radius, color))
            for state, color in (
                ("normal", fill), ("hover", hover), ("pressed", pressed),
                ("disabled", disabled_fill),
            )
        }
        super().__init__(
            parent, text=text, image=self._images["normal"], compound="center",
            bg=parent.cget("bg"), fg=fg, font=font, cursor="hand2",
            borderwidth=0, padx=0, pady=0, highlightthickness=0,
        )
        self.command = command
        self.fg = fg
        self.disabled_fg = disabled_fg
        self.enabled = True
        self.hovering = False
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<ButtonPress-1>", self._on_press)
        self.bind("<ButtonRelease-1>", self._on_release)

    def _show(self, state):
        self.configure(image=self._images[state])

    def _on_enter(self, _event):
        self.hovering = True
        if self.enabled:
            self._show("hover")

    def _on_leave(self, _event):
        self.hovering = False
        if self.enabled:
            self._show("normal")

    def _on_press(self, _event):
        if self.enabled:
            self._show("pressed")

    def _on_release(self, event):
        if not self.enabled:
            return
        inside = 0 <= event.x < self.winfo_width() and 0 <= event.y < self.winfo_height()
        self._show("hover" if inside else "normal")
        if inside and self.command:
            self.command()

    def set_enabled(self, enabled):
        if enabled == self.enabled:
            return
        self.enabled = enabled
        self.configure(
            fg=self.fg if enabled else self.disabled_fg,
            cursor="hand2" if enabled else "arrow",
        )
        self._show(("hover" if self.hovering else "normal") if enabled else "disabled")


class IconButton(tk.Label):
    """An image button that brightens on hover."""

    def __init__(self, parent, icon_name, size, command):
        super().__init__(
            parent, bg=parent.cget("bg"), cursor="hand2",
            borderwidth=0, padx=0, pady=0, highlightthickness=0,
        )
        self.command = command
        self.hovering = False
        self._images = {}
        self.set_icon(icon_name, size)
        self.bind("<Enter>", lambda _event: self._hover(True))
        self.bind("<Leave>", lambda _event: self._hover(False))
        self.bind("<ButtonRelease-1>", self._on_release)

    def set_icon(self, icon_name, size, opacity=1.0):
        key = (icon_name, size, opacity)
        if key not in self._images:
            self._images[key] = (
                ImageTk.PhotoImage(icon_image(icon_name, size, opacity=opacity)),
                ImageTk.PhotoImage(
                    icon_image(icon_name, size, brightness=1.15, opacity=opacity)
                ),
            )
        self._current = self._images[key]
        self.configure(image=self._current[1 if self.hovering else 0])

    def _hover(self, hovering):
        self.hovering = hovering
        self.configure(image=self._current[1 if hovering else 0])

    def _on_release(self, event):
        inside = 0 <= event.x < self.winfo_width() and 0 <= event.y < self.winfo_height()
        if inside and self.command:
            self.command()


class Slider(tk.Canvas):
    """A slim slider with a rounded track and a knob that appears on hover."""

    KNOB = 14
    LINE = 4

    def __init__(self, parent, width=None, command=None, on_release=None,
                 on_wheel=None, always_show_knob=False):
        super().__init__(
            parent, height=self.KNOB + 4, bg=parent.cget("bg"),
            highlightthickness=0, borderwidth=0, cursor="hand2",
        )
        if width:
            self.configure(width=width)
        self.command = command
        self.on_release = on_release
        self.always_show_knob = always_show_knob
        self.value = 0.0
        self.enabled = True
        self.dragging = False
        self.hovering = False
        self._knob_photo = ImageTk.PhotoImage(circle_image(self.KNOB, TEXT))
        self._track = self.create_line(
            0, 0, 0, 0, fill=TRACK, width=self.LINE, capstyle="round"
        )
        self._fill = self.create_line(
            0, 0, 0, 0, fill=ACCENT, width=self.LINE, capstyle="round"
        )
        self._knob = self.create_image(0, 0, image=self._knob_photo)
        self.bind("<Configure>", lambda _event: self._draw())
        self.bind("<Enter>", lambda _event: self._set_hover(True))
        self.bind("<Leave>", lambda _event: self._set_hover(False))
        self.bind("<ButtonPress-1>", self._on_press)
        self.bind("<B1-Motion>", self._on_drag)
        self.bind("<ButtonRelease-1>", self._on_button_release)
        if on_wheel:
            self.bind(
                "<MouseWheel>",
                lambda event: on_wheel(1 if event.delta > 0 else -1),
            )

    def _bounds(self):
        pad = self.KNOB // 2 + 1
        return pad, max(pad + 1, self.winfo_width() - pad)

    def _draw(self):
        start, end = self._bounds()
        middle = self.winfo_height() // 2
        x = start + (end - start) * self.value
        self.coords(self._track, start, middle, end, middle)
        self.coords(self._fill, start, middle, x, middle)
        self.coords(self._knob, x, middle)
        self.itemconfigure(
            self._fill, state="normal" if self.enabled and self.value > 0 else "hidden"
        )
        show_knob = self.enabled and (
            self.always_show_knob or self.hovering or self.dragging
        )
        self.itemconfigure(self._knob, state="normal" if show_knob else "hidden")

    def _set_hover(self, hovering):
        self.hovering = hovering
        self._draw()

    def _value_at(self, x):
        start, end = self._bounds()
        return min(1.0, max(0.0, (x - start) / (end - start)))

    def _on_press(self, event):
        if not self.enabled:
            return
        self.dragging = True
        self._on_drag(event)

    def _on_drag(self, event):
        if not self.dragging:
            return
        self.value = self._value_at(event.x)
        self._draw()
        if self.command:
            self.command(self.value)

    def _on_button_release(self, event):
        if not self.dragging:
            return
        self.dragging = False
        self.value = self._value_at(event.x)
        self._draw()
        if self.on_release:
            self.on_release(self.value)

    def set(self, value):
        if self.dragging:
            return
        self.value = min(1.0, max(0.0, value))
        self._draw()

    def set_enabled(self, enabled):
        self.enabled = enabled
        if not enabled:
            self.dragging = False
        self.configure(cursor="hand2" if enabled else "arrow")
        self._draw()


# --------------------------------------------------------------------- app ---

class AutoPlayerApp:
    def __init__(self, root):
        self.root = root
        self.root.title(APP_NAME)
        self.root.iconbitmap(asset_path("JMusicPlayer.ico"))
        self.root.geometry("760x640")
        self.root.minsize(640, 560)
        self.root.configure(bg=BACKGROUND)
        use_dark_title_bar(self.root)

        self.settings_path = default_settings_path()
        settings, settings_error = load_settings(self.settings_path)
        saved_volume = settings.get("volume")
        if saved_volume is None:
            saved_volume = _read_windows_system_volume()
        if saved_volume is None:
            saved_volume = 0.7
        self.last_volume = min(1.0, max(0.0, saved_volume))
        self.muted = settings.get("muted", False)
        self.compact = settings.get("compact") is True
        self.full_geometry = None
        self.save_job = None

        pygame.mixer.init()
        pygame.mixer.music.set_volume(self._effective_volume())

        self.tracks = []
        self.track_limit = MIN_TRACK_LIMIT
        self.current_index = None
        self.paused = False
        self.seek_offset = 0.0
        self.closing = False
        self.download_results = queue.Queue()
        # Download folders that exist but are not yet owned by a queued track.
        self.active_temp_dirs = set()
        self.temp_dirs_lock = threading.Lock()

        threading.Thread(target=cleanup_stale_temp_dirs, daemon=True).start()

        self._configure_styles()
        self._load_images()
        self._build_ui()
        self._refresh_queue()
        self._set_idle_display()
        self._update_volume_display()
        if self.compact:
            self.compact = False
            self.root.update_idletasks()
            self._set_compact(True, save=False)

        self.root.bind_all("<KeyPress>", self._handle_keyboard_shortcut)
        self.root.bind_all("<Button-1>", self._handle_click_outside_queue, add="+")
        if settings_error:
            self._set_status(settings_error, error=True)
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.root.after(150, self._process_download_results)
        self.root.after(400, self._check_track_finished)

    # ------------------------------------------------------------ setup ---

    def _configure_styles(self):
        style = ttk.Style()
        style.theme_use("clam")
        style.configure(
            "Queue.Treeview",
            background=SURFACE,
            fieldbackground=SURFACE,
            foreground=MUTED,
            borderwidth=0,
            relief="flat",
            rowheight=32,
            font=(FONT, 10),
        )
        style.map(
            "Queue.Treeview",
            background=[("selected", SELECTED)],
            foreground=[("selected", TEXT)],
        )
        style.layout("Queue.Treeview", [("Queue.Treeview.treearea", {"sticky": "nswe"})])
        style.layout(
            "Queue.Vertical.TScrollbar",
            [("Vertical.Scrollbar.trough", {
                "sticky": "ns",
                "children": [("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})],
            })],
        )
        style.configure(
            "Queue.Vertical.TScrollbar",
            background=SURFACE_HOVER,
            troughcolor=SURFACE,
            bordercolor=SURFACE,
            lightcolor=SURFACE_HOVER,
            darkcolor=SURFACE_HOVER,
            gripcount=0,
            arrowsize=8,
        )
        style.map(
            "Queue.Vertical.TScrollbar",
            background=[("active", SUBTLE)],
            lightcolor=[("active", SUBTLE)],
            darkcolor=[("active", SUBTLE)],
        )

    def _load_images(self):
        self.header_logo = ImageTk.PhotoImage(icon_image("JMusicPlayer.png", 28))
        self.art_logo = ImageTk.PhotoImage(icon_image("JMusicPlayer.png", 56))
        self.art_logo_idle = ImageTk.PhotoImage(
            icon_image("JMusicPlayer.png", 56, opacity=0.35)
        )
        self.version_pill = ImageTk.PhotoImage(rounded_rect_image(56, 22, 11, SURFACE_HIGH))

    def _build_ui(self):
        self.root.grid_columnconfigure(0, weight=1)
        self.root.grid_rowconfigure(2, weight=1)

        # Header
        header = self.header = tk.Frame(self.root, bg=BACKGROUND)
        header.grid(row=0, column=0, sticky="ew", padx=20, pady=(18, 14))
        header.grid_columnconfigure(1, weight=1)
        tk.Label(header, image=self.header_logo, bg=BACKGROUND).grid(
            row=0, column=0, padx=(0, 10)
        )
        tk.Label(
            header, text=APP_NAME, bg=BACKGROUND, fg=TEXT, font=(FONT_SEMIBOLD, 14),
        ).grid(row=0, column=1, sticky="w")
        tk.Label(
            header, text=VERSION, image=self.version_pill, compound="center",
            bg=BACKGROUND, fg=MUTED, font=(FONT, 8), borderwidth=0,
        ).grid(row=0, column=2, sticky="e")

        # Link input
        input_row = self.input_row = tk.Frame(self.root, bg=BACKGROUND)
        input_row.grid(row=1, column=0, sticky="ew", padx=20, pady=(0, 14))
        input_row.grid_columnconfigure(0, weight=1)

        field = RoundedPanel(
            input_row, SURFACE_HIGH, radius=20, padding=(18, 9), auto_height=True
        )
        field.grid(row=0, column=0, sticky="ew", padx=(0, 10))
        field.body.grid_columnconfigure(0, weight=1)
        self.url_entry = tk.Entry(
            field.body,
            bg=SURFACE_HIGH,
            fg=SUBTLE,
            insertbackground=TEXT,
            relief="flat",
            borderwidth=0,
            highlightthickness=0,
            font=(FONT, 10),
        )
        self.url_entry.insert(0, PLACEHOLDER)
        self.url_entry.grid(row=0, column=0, sticky="ew", ipady=3)
        self.url_entry.bind("<FocusIn>", self._clear_placeholder)
        self.url_entry.bind("<FocusOut>", self._restore_placeholder)
        self.url_entry.bind("<Return>", lambda _event: self.add_track())
        for widget in (field, field.body):
            widget.bind("<Button-1>", lambda _event: self.url_entry.focus_set())

        self.add_button = PillButton(
            input_row, "Add", self.add_track, 84, 40,
            fill=ACCENT, hover=ACCENT_HOVER, pressed=ACCENT_PRESSED, fg=ACCENT_TEXT,
        )
        self.add_button.grid(row=0, column=1, padx=(0, 8))
        self.clear_button = PillButton(
            input_row, "Clear", self.clear_queue, 84, 40,
            fill=SURFACE_HIGH, hover=SURFACE_HOVER, pressed=SURFACE, fg=TEXT,
        )
        self.clear_button.grid(row=0, column=2)

        # Queue card
        queue_card = self.queue_card = RoundedPanel(self.root, SURFACE, padding=(16, 14))
        queue_card.grid(row=2, column=0, sticky="nsew", padx=20)
        queue_body = queue_card.body
        queue_body.grid_columnconfigure(0, weight=1)
        queue_body.grid_rowconfigure(1, weight=1)

        queue_header = tk.Frame(queue_body, bg=SURFACE)
        queue_header.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        queue_header.grid_columnconfigure(1, weight=1)
        tk.Label(
            queue_header, text="Up next", bg=SURFACE, fg=TEXT, font=(FONT_SEMIBOLD, 11),
        ).grid(row=0, column=0, sticky="w")
        tk.Label(
            queue_header, text="Track limit", bg=SURFACE, fg=SUBTLE, font=(FONT, 9),
        ).grid(row=0, column=1, sticky="e", padx=(0, 8))
        self.limit_down_button = self._stepper_button(
            queue_header, "−", -TRACK_LIMIT_STEP
        )
        self.limit_down_button.grid(row=0, column=2)
        self.count_label = tk.Label(
            queue_header, text="", bg=SURFACE, fg=MUTED, font=(FONT, 9), width=9,
        )
        self.count_label.grid(row=0, column=3)
        self.limit_up_button = self._stepper_button(queue_header, "+", TRACK_LIMIT_STEP)
        self.limit_up_button.grid(row=0, column=4)

        self.queue_tree = ttk.Treeview(
            queue_body,
            columns=("number", "title", "time"),
            show="",
            style="Queue.Treeview",
            selectmode="browse",
            takefocus=True,
        )
        self.queue_tree.column("number", width=40, minwidth=40, anchor="center", stretch=False)
        self.queue_tree.column("title", width=300, anchor="w", stretch=True)
        self.queue_tree.column("time", width=72, minwidth=72, anchor="e", stretch=False)
        self.queue_tree.tag_configure("current", foreground=ACCENT, font=(FONT_SEMIBOLD, 10))
        self.queue_tree.tag_configure("pending", foreground=SUBTLE)
        self.queue_tree.grid(row=1, column=0, sticky="nsew")
        self.queue_tree.bind("<Double-Button-1>", self._play_clicked)
        self.queue_tree.bind("<Return>", self._play_selected)
        # Handle shortcuts on the tree itself so its built-in arrow and space
        # bindings don't also run.
        self.queue_tree.bind("<KeyPress>", self._handle_keyboard_shortcut)

        self.queue_scrollbar = ttk.Scrollbar(
            queue_body, orient="vertical", command=self.queue_tree.yview,
            style="Queue.Vertical.TScrollbar",
        )
        self.queue_scrollbar.grid(row=1, column=1, sticky="ns", padx=(6, 0))
        self.queue_tree.configure(yscrollcommand=self._update_queue_scrollbar)

        self.empty_state = tk.Frame(queue_body, bg=SURFACE)
        tk.Label(
            self.empty_state, text="Your queue is empty", bg=SURFACE, fg=TEXT,
            font=(FONT_SEMIBOLD, 11),
        ).pack()
        tk.Label(
            self.empty_state, text="Paste a YouTube video or playlist link above to start listening.",
            bg=SURFACE, fg=MUTED, font=(FONT, 9),
        ).pack(pady=(2, 0))

        # Player card
        player_card = self.player_card = RoundedPanel(
            self.root, SURFACE, padding=(18, 16), auto_height=True
        )
        player_card.grid(row=3, column=0, sticky="ew", padx=20, pady=(14, 20))
        player = player_card.body
        player.grid_columnconfigure(1, weight=1)

        self.art_label = tk.Label(player, image=self.art_logo_idle, bg=SURFACE)
        self.art_label.grid(row=0, column=0, rowspan=2, padx=(0, 14))
        self.title_label = tk.Label(
            player, text="", bg=SURFACE, fg=TEXT, anchor="w",
            font=(FONT_SEMIBOLD, 12),
        )
        self.title_label.grid(row=0, column=1, sticky="sew")
        self.status_label = tk.Label(
            player, text="", bg=SURFACE, fg=MUTED, anchor="w", font=(FONT, 9),
        )
        self.status_label.grid(row=1, column=1, sticky="new")
        self.compact_button = PillButton(
            player, "▴", self.toggle_compact, 28, 24,
            fill=SURFACE_HIGH, hover=SURFACE_HOVER, pressed=SURFACE, fg=MUTED,
            font=(FONT, 9), radius=8,
        )
        self.compact_button.grid(row=0, column=2, rowspan=2, sticky="ne", padx=(10, 0))
        # A tiny requested width stops long titles from widening the window;
        # the grid stretches the labels to the available space.
        self.title_label.configure(width=1)
        self.status_label.configure(width=1)

        progress_row = tk.Frame(player, bg=SURFACE)
        progress_row.grid(row=2, column=0, columnspan=3, sticky="ew", pady=(12, 4))
        progress_row.grid_columnconfigure(1, weight=1)
        self.elapsed_label = tk.Label(
            progress_row, text="0:00", bg=SURFACE, fg=MUTED, font=(FONT, 8), width=5,
            anchor="w",
        )
        self.elapsed_label.grid(row=0, column=0)
        self.progress_slider = Slider(
            progress_row, command=self._preview_seek, on_release=self._seek,
        )
        self.progress_slider.grid(row=0, column=1, sticky="ew", padx=4)
        self.total_label = tk.Label(
            progress_row, text="0:00", bg=SURFACE, fg=MUTED, font=(FONT, 8), width=5,
            anchor="e",
        )
        self.total_label.grid(row=0, column=2)

        controls = tk.Frame(player, bg=SURFACE)
        controls.grid(row=3, column=0, columnspan=3, sticky="ew")
        controls.grid_columnconfigure(0, weight=1, uniform="side")
        controls.grid_columnconfigure(2, weight=1, uniform="side")

        tk.Label(
            controls, text="Space  play · ← →  skip · M  mute · C  mini", bg=SURFACE, fg=SUBTLE,
            font=(FONT, 8), anchor="w",
        ).grid(row=0, column=0, sticky="w")

        transport = tk.Frame(controls, bg=SURFACE)
        transport.grid(row=0, column=1)
        self.previous_button = IconButton(transport, "Previous.png", 38, self.previous_track)
        self.previous_button.grid(row=0, column=0, padx=6)
        self.play_button = IconButton(transport, "play.png", 54, self.toggle_play)
        self.play_button.grid(row=0, column=1, padx=6)
        self.next_button = IconButton(transport, "next.png", 38, self.next_track)
        self.next_button.grid(row=0, column=2, padx=6)
        self.stop_button = IconButton(transport, "stop.png", 38, self.stop_and_remove_current)
        self.stop_button.grid(row=0, column=3, padx=6)

        volume_area = tk.Frame(controls, bg=SURFACE)
        volume_area.grid(row=0, column=2, sticky="e")
        self.volume_button = IconButton(volume_area, "volume.png", 20, self._toggle_mute)
        self.volume_button.grid(row=0, column=0, padx=(0, 8))
        self.volume_slider = Slider(
            volume_area, width=120, command=self._on_volume_slider,
            on_wheel=lambda direction: self._adjust_volume(0.05 * direction),
            always_show_knob=True,
        )
        self.volume_slider.grid(row=0, column=1)

    def toggle_compact(self):
        self._set_compact(not self.compact)

    def _set_compact(self, compact, save=True):
        """Show only the player card (compact) or the full window."""
        if compact == self.compact:
            return
        self.compact = compact
        if self.root.state() == "zoomed":
            self.root.state("normal")
        if compact:
            self.root.update_idletasks()
            self.full_geometry = self.root.geometry()
            if self.root.focus_get() is self.url_entry:
                self.root.focus_set()
            for widget in (self.header, self.input_row, self.queue_card):
                widget.grid_remove()
            self.player_card.grid_configure(pady=(20, 20))
            self.compact_button.configure(text="▾")
            self.root.update_idletasks()
            self.player_card._fit_height()
            self.root.update_idletasks()
            width = self.root.winfo_width()
            height = self.root.winfo_reqheight()
            self.root.minsize(640, height)
            self.root.resizable(True, False)
            self.root.geometry(f"{width}x{height}")
        else:
            for widget in (self.header, self.input_row, self.queue_card):
                widget.grid()
            self.player_card.grid_configure(pady=(14, 20))
            self.compact_button.configure(text="▴")
            self.root.resizable(True, True)
            self.root.minsize(640, 560)
            if self.full_geometry:
                # Keep the current width and position; restore the old height.
                height = self.full_geometry.split("+", 1)[0].split("x")[1]
                self.root.geometry(f"{self.root.winfo_width()}x{height}")
        if save:
            self._schedule_save()

    def _stepper_button(self, parent, text, amount):
        return PillButton(
            parent, text, lambda: self._change_track_limit(amount), 26, 24,
            fill=SURFACE_HIGH, hover=SURFACE_HOVER, pressed=SURFACE, fg=TEXT,
            font=(FONT_SEMIBOLD, 10), radius=8, disabled_fill="#201c19",
        )

    def _update_queue_scrollbar(self, first, last):
        if float(first) <= 0.0 and float(last) >= 1.0:
            self.queue_scrollbar.grid_remove()
        else:
            self.queue_scrollbar.grid()
        self.queue_scrollbar.set(first, last)

    # ---------------------------------------------------------- display ---

    def _set_status(self, text, error=False):
        self.status_label.config(text=text, fg=ACCENT if error else MUTED)

    def _set_idle_display(self):
        self.play_button.set_icon("play.png", 54)
        self.title_label.config(text="Nothing playing")
        self.art_label.config(image=self.art_logo_idle)
        self.root.title(APP_NAME)
        self.seek_offset = 0.0
        self.progress_slider.set(0)
        self.progress_slider.set_enabled(False)
        self.elapsed_label.config(text="0:00")
        self.total_label.config(text="0:00")

    def _clear_placeholder(self, _event):
        if self.url_entry.get() == PLACEHOLDER:
            self.url_entry.delete(0, tk.END)
            self.url_entry.config(fg=TEXT)

    def _restore_placeholder(self, _event):
        if not self.url_entry.get().strip():
            self.url_entry.delete(0, tk.END)
            self.url_entry.insert(0, PLACEHOLDER)
            self.url_entry.config(fg=SUBTLE)

    @staticmethod
    def _track_iid(track):
        return f"track-{id(track)}"

    def _track_time_text(self, track):
        if track.get("path"):
            return format_time(track.get("duration"))
        if track.get("progress") is not None:
            return f"{track['progress']}%"
        return "…"

    def _refresh_queue(self):
        self.count_label.config(text=f"{len(self.tracks)} / {self.track_limit}")
        self.limit_down_button.set_enabled(self.track_limit > MIN_TRACK_LIMIT)
        self.limit_up_button.set_enabled(self.track_limit < MAX_TRACK_LIMIT)

        selected = self.queue_tree.selection()
        self.queue_tree.delete(*self.queue_tree.get_children())
        for index, track in enumerate(self.tracks):
            is_current = index == self.current_index
            if is_current:
                tags = ("current",)
            elif not track.get("path"):
                tags = ("pending",)
            else:
                tags = ()
            self.queue_tree.insert(
                "", "end", iid=self._track_iid(track), tags=tags,
                values=(
                    "♪" if is_current else index + 1,
                    track["title"],
                    self._track_time_text(track),
                ),
            )
        still_selected = [iid for iid in selected if self.queue_tree.exists(iid)]
        if still_selected:
            self.queue_tree.selection_set(still_selected)

        if self.tracks:
            self.empty_state.place_forget()
        else:
            self.empty_state.place(relx=0.5, rely=0.45, anchor="center")

    def _change_track_limit(self, amount):
        self.track_limit = min(
            MAX_TRACK_LIMIT, max(MIN_TRACK_LIMIT, self.track_limit + amount)
        )
        self._refresh_queue()

    def _track_index(self, track):
        return next(
            (index for index, queued_track in enumerate(self.tracks) if queued_track is track),
            None,
        )

    # -------------------------------------------------------- downloads ---

    def add_track(self):
        url = self.url_entry.get().strip()
        if url == PLACEHOLDER or not is_youtube_url(url):
            self._set_status("Enter a valid YouTube link", error=True)
            return

        if len(self.tracks) >= self.track_limit:
            self._set_status("Track limit reached; increase it to add more", error=True)
            return

        self.url_entry.delete(0, tk.END)
        self._restore_placeholder(None)
        self.queue_tree.focus_set()
        track = {"url": url, "title": "Reading link…", "path": None, "temp_dir": None}
        self.tracks.append(track)
        self._refresh_queue()
        self._set_status("Reading link and building queue…")
        threading.Thread(target=self._read_link, args=(track,), daemon=True).start()

    def _read_link(self, request_track):
        try:
            with yt_dlp.YoutubeDL({
                "noplaylist": False,
                "extract_flat": "in_playlist",
                "ignoreerrors": True,
                "quiet": True,
                "no_warnings": True,
                "no_color": True,
            }) as downloader:
                info = downloader.extract_info(request_track["url"], download=False)
            items = extract_queue_items(info)
            if not self.closing:
                self.download_results.put(("items", request_track, items))
        except Exception as error:
            if not self.closing:
                self.download_results.put(("link_error", request_track, friendly_error(error)))

    def _download_tracks(self, tracks):
        for track in tracks:
            if self.closing:
                return
            if self._track_index(track) is None:
                continue
            temp_dir = tempfile.mkdtemp(prefix=TEMP_PREFIX)
            self._track_temp_dir(temp_dir, True)
            try:
                def report_progress(data):
                    if data.get("status") != "downloading":
                        return
                    total = data.get("total_bytes") or data.get("total_bytes_estimate")
                    downloaded = data.get("downloaded_bytes")
                    if total and downloaded is not None and not self.closing:
                        percent = min(100, int(downloaded * 100 / total))
                        self.download_results.put(("progress", track, percent))

                options = {
                    "format": "bestaudio/best",
                    "noplaylist": True,
                    "outtmpl": os.path.join(temp_dir, "audio.%(ext)s"),
                    "ffmpeg_location": imageio_ffmpeg.get_ffmpeg_exe(),
                    "postprocessors": [{
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": "mp3",
                        "preferredquality": "192",
                    }],
                    "quiet": True,
                    "no_warnings": True,
                    "no_color": True,
                    "progress_hooks": [report_progress],
                }
                with yt_dlp.YoutubeDL(options) as downloader:
                    info = downloader.extract_info(track["url"], download=True)
                    if not info:
                        raise ValueError(UNAVAILABLE_MESSAGE)
                    audio_path = os.path.splitext(downloader.prepare_filename(info))[0] + ".mp3"
                if self.closing:
                    shutil.rmtree(temp_dir, ignore_errors=True)
                    self._track_temp_dir(temp_dir, False)
                    return
                self.download_results.put((
                    "ready", track, info.get("title") or track["title"],
                    audio_path, temp_dir, info.get("duration"),
                ))
            except Exception as error:
                shutil.rmtree(temp_dir, ignore_errors=True)
                self._track_temp_dir(temp_dir, False)
                if not self.closing:
                    self.download_results.put(("track_error", track, friendly_error(error)))

    def _track_temp_dir(self, temp_dir, active):
        with self.temp_dirs_lock:
            if active:
                self.active_temp_dirs.add(temp_dir)
            else:
                self.active_temp_dirs.discard(temp_dir)

    def _process_download_results(self):
        if self.closing:
            return
        while True:
            try:
                result = self.download_results.get_nowait()
            except queue.Empty:
                break

            result_type, track = result[:2]
            track_index = self._track_index(track)

            if result_type == "ready" and track_index is None:
                # The track was removed while it downloaded.
                temp_dir = result[4]
                shutil.rmtree(temp_dir, ignore_errors=True)
                self._track_temp_dir(temp_dir, False)
                continue
            if track_index is None:
                continue

            if result_type == "progress":
                track["progress"] = result[2]
                iid = self._track_iid(track)
                if self.queue_tree.exists(iid):
                    self.queue_tree.set(iid, "time", self._track_time_text(track))
                continue

            if result_type in ("link_error", "track_error"):
                self.tracks.pop(track_index)
                if self.current_index is not None and track_index < self.current_index:
                    self.current_index -= 1
                verb = "add link" if result_type == "link_error" else "add track"
                self._set_status(f"Could not {verb}: {result[2]}", error=True)
                self._refresh_queue()
                continue

            if result_type == "items":
                items = result[2]
                available_slots = max(0, self.track_limit - (len(self.tracks) - 1))
                queued_tracks = [
                    {
                        "url": item["url"],
                        "title": item["title"],
                        "duration": item.get("duration"),
                        "path": None,
                        "temp_dir": None,
                    }
                    for item in items[:available_slots]
                ]
                self.tracks[track_index:track_index + 1] = queued_tracks
                if self.current_index is not None and track_index < self.current_index:
                    self.current_index += len(queued_tracks) - 1
                if queued_tracks:
                    suffix = "; track limit reached" if len(queued_tracks) < len(items) else ""
                    count = len(queued_tracks)
                    self._set_status(
                        f"Queued {count} track{'s' if count != 1 else ''}{suffix}; downloading…"
                    )
                    threading.Thread(
                        target=self._download_tracks, args=(queued_tracks,), daemon=True
                    ).start()
                else:
                    self._set_status("Track limit reached; increase it to add more", error=True)
                self._refresh_queue()
                continue

            # "ready"
            _, _, title, path, temp_dir, duration = result
            self._track_temp_dir(temp_dir, False)
            track.update(
                title=title,
                path=path,
                temp_dir=temp_dir,
                duration=duration or track.get("duration"),
                progress=None,
            )
            self._set_status(f"Added: {title}")
            self._refresh_queue()
            if self.current_index is None:
                self._play_track(track_index)

        self.root.after(150, self._process_download_results)

    # --------------------------------------------------------- playback ---

    def _play_clicked(self, event):
        iid = self.queue_tree.identify_row(event.y)
        if iid:
            self._play_track(self.queue_tree.index(iid))
        return "break"

    def _play_selected(self, _event=None):
        selection = self.queue_tree.selection()
        if selection:
            self._play_track(self.queue_tree.index(selection[0]))
        return "break"

    def _play_track(self, index, start=0.0):
        if not 0 <= index < len(self.tracks):
            return
        track = self.tracks[index]
        if not track.get("path"):
            self._set_status("Track is still downloading…")
            return
        try:
            pygame.mixer.music.load(track["path"])
            pygame.mixer.music.play(start=start)
        except (pygame.error, OSError) as error:
            self._set_status(f"Playback error: {friendly_error(error)}", error=True)
            return

        self.current_index = index
        self.paused = False
        self.seek_offset = start
        duration = track.get("duration")
        self.play_button.set_icon("pause.png", 54)
        self.art_label.config(image=self.art_logo)
        self.title_label.config(text=track["title"])
        self.root.title(f"{track['title']} · {APP_NAME}")
        self._set_status("Now playing")
        self.progress_slider.set_enabled(bool(duration))
        self.total_label.config(text=format_time(duration) or "--:--")
        self._update_playback_progress()
        self._refresh_queue()
        self.queue_tree.see(self._track_iid(track))

    def _current_position(self):
        return self.seek_offset + max(0, pygame.mixer.music.get_pos()) / 1000

    def _current_duration(self):
        if self.current_index is not None and self.current_index < len(self.tracks):
            return self.tracks[self.current_index].get("duration") or 0
        return 0

    def _update_playback_progress(self):
        position = self._current_position()
        duration = self._current_duration()
        if not self.progress_slider.dragging:
            self.elapsed_label.config(text=format_time(position))
        self.progress_slider.set(position / duration if duration else 0)

    def _preview_seek(self, fraction):
        duration = self._current_duration()
        if duration:
            self.elapsed_label.config(text=format_time(fraction * duration))

    def _seek(self, fraction):
        duration = self._current_duration()
        if self.current_index is None or not duration:
            return
        start = min(fraction * duration, max(0.0, duration - 0.5))
        try:
            pygame.mixer.music.play(start=start)
        except (pygame.error, OSError) as error:
            self._set_status(f"Could not seek: {friendly_error(error)}", error=True)
            return
        self.seek_offset = start
        if self.paused:
            pygame.mixer.music.pause()
        self._update_playback_progress()

    def toggle_play(self):
        if self.current_index is not None and self.tracks[self.current_index].get("path"):
            if self.paused:
                pygame.mixer.music.unpause()
                self.paused = False
                self.play_button.set_icon("pause.png", 54)
                self._set_status("Now playing")
            elif pygame.mixer.music.get_busy():
                pygame.mixer.music.pause()
                self.paused = True
                self.play_button.set_icon("play.png", 54)
                self._set_status("Paused")
            else:
                self._play_track(self.current_index)
            return

        start = self.current_index if self.current_index is not None else 0
        for index in range(start, len(self.tracks)):
            if self.tracks[index].get("path"):
                self._play_track(index)
                return
        self._set_status("Add a track to start listening")

    def next_track(self):
        if self.current_index is None:
            self.toggle_play()
            return
        for index in range(self.current_index + 1, len(self.tracks)):
            if self.tracks[index].get("path"):
                self._play_track(index)
                return
        self._set_status("No more tracks in the queue")

    def previous_track(self):
        if self.current_index is None:
            self.toggle_play()
            return
        if self._current_position() <= RESTART_THRESHOLD_SECONDS:
            for index in range(self.current_index - 1, -1, -1):
                if self.tracks[index].get("path"):
                    self._play_track(index)
                    return
        self._play_track(self.current_index)

    def _remove_current_track(self):
        pygame.mixer.music.stop()
        pygame.mixer.music.unload()
        removed_index = self.current_index
        removed_track = self.tracks.pop(removed_index)
        if removed_track.get("temp_dir"):
            shutil.rmtree(removed_track["temp_dir"], ignore_errors=True)
        self.current_index = None
        self.paused = False
        self._set_idle_display()
        self._refresh_queue()
        return removed_index

    def _play_next_ready(self, start_index):
        for index in range(start_index, len(self.tracks)):
            if self.tracks[index].get("path"):
                self._play_track(index)
                return True
        return False

    def stop_and_remove_current(self):
        if self.current_index is None:
            self._set_status("No track is playing")
            return
        self._remove_current_track()
        self._set_status("Track stopped and removed")
        self._play_next_ready(0)

    def clear_queue(self):
        if self.current_index is not None:
            pygame.mixer.music.stop()
            pygame.mixer.music.unload()
        for track in self.tracks:
            if track.get("temp_dir"):
                shutil.rmtree(track["temp_dir"], ignore_errors=True)

        self.tracks.clear()
        self.current_index = None
        self.paused = False
        self._set_idle_display()
        self._set_status("Queue cleared")
        self._refresh_queue()

    def _check_track_finished(self):
        if self.closing:
            return
        if self.current_index is not None and not self.paused:
            if pygame.mixer.music.get_busy():
                self._update_playback_progress()
            else:
                finished_index = self._remove_current_track()
                if not self._play_next_ready(finished_index):
                    message = "Queue finished" if not self.tracks else "Waiting for next track…"
                    self._set_status(message)
        self.root.after(400, self._check_track_finished)

    # ------------------------------------------------------------ input ---

    def _handle_keyboard_shortcut(self, event):
        if event.widget.winfo_class() in ("Entry", "TEntry", "Text"):
            return None

        shortcuts = {
            "space": self.toggle_play,
            "Right": self.next_track,
            "Left": self.previous_track,
            "equal": lambda: self._adjust_volume(0.05),
            "plus": lambda: self._adjust_volume(0.05),
            "minus": lambda: self._adjust_volume(-0.05),
            "s": self.stop_and_remove_current,
            "S": self.stop_and_remove_current,
            "m": self._toggle_mute,
            "M": self._toggle_mute,
            "c": self.toggle_compact,
            "C": self.toggle_compact,
        }
        action = shortcuts.get(event.keysym)
        if action:
            action()
            return "break"
        return None

    def _handle_click_outside_queue(self, event):
        if event.widget is self.queue_tree:
            return
        selection = self.queue_tree.selection()
        if selection:
            self.queue_tree.selection_remove(*selection)
        if (
            event.widget is not self.url_entry
            and self.root.focus_get() is self.url_entry
        ):
            self.root.focus_set()

    # ----------------------------------------------------------- volume ---

    def _effective_volume(self):
        return 0.0 if self.muted else self.last_volume

    def _update_volume_display(self):
        self.volume_slider.set(self._effective_volume())
        self.volume_button.set_icon("volume.png", 20, opacity=0.35 if self.muted else 1.0)

    def _apply_volume(self):
        pygame.mixer.music.set_volume(self._effective_volume())
        self._update_volume_display()
        self._schedule_save()

    def _on_volume_slider(self, value):
        volume = min(1.0, max(0.0, float(value)))
        if volume > 0:
            self.last_volume = volume
            self.muted = False
        else:
            self.muted = True
        self._apply_volume()

    def _adjust_volume(self, amount):
        volume = min(1.0, max(0.0, self._effective_volume() + amount))
        if volume <= 0.001:
            self.muted = True
        else:
            self.last_volume = volume
            self.muted = False
        self._apply_volume()

    def _toggle_mute(self):
        self.muted = not self.muted
        if not self.muted and self.last_volume <= 0:
            self.last_volume = 0.5
        self._apply_volume()

    def _schedule_save(self):
        """Save settings once the user stops changing the volume."""
        if self.save_job is not None:
            self.root.after_cancel(self.save_job)
        self.save_job = self.root.after(SETTINGS_SAVE_DELAY_MS, self._save_settings_now)

    def _save_settings_now(self):
        if self.save_job is not None:
            self.root.after_cancel(self.save_job)
            self.save_job = None
        error = save_settings(
            self.settings_path,
            {"volume": self.last_volume, "muted": self.muted, "compact": self.compact},
        )
        if error and not self.closing:
            self._set_status(error, error=True)

    # ------------------------------------------------------------ close ---

    def close(self):
        self.closing = True
        self._save_settings_now()
        pygame.mixer.quit()
        temp_dirs = {track["temp_dir"] for track in self.tracks if track.get("temp_dir")}
        with self.temp_dirs_lock:
            temp_dirs.update(self.active_temp_dirs)
        for temp_dir in temp_dirs:
            shutil.rmtree(temp_dir, ignore_errors=True)
        self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    app = AutoPlayerApp(root)
    root.mainloop()
