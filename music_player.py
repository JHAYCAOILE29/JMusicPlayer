import ctypes
import json
import os
import queue
import shutil
import tempfile
import threading
import tkinter as tk
import uuid
from tkinter import ttk
from urllib.parse import urlparse

import imageio_ffmpeg
import pygame
import yt_dlp


BACKGROUND = "#14110f"
PANEL = "#1c1815"
FIELD = "#211c18"
BORDER = "#39312b"
TEXT = "#f4eee8"
MUTED = "#a79d94"
ACCENT = "#ff693c"
ACCENT_DARK = "#71351f"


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


class AutoPlayerApp:
    def __init__(self, root):
        self.root = root
        self.root.title("JMusicPlayer")
        asset_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "asset")
        self.root.iconbitmap(os.path.join(asset_dir, "JMusicPlayer.ico"))
        self.root.geometry("640x360")
        self.root.resizable(False, False)
        self.root.configure(bg=BACKGROUND)

        self.settings_path = self._get_settings_path()
        settings, self.settings_error = self._load_settings()
        saved_volume = settings.get("volume")
        if saved_volume is None:
            saved_volume = _read_windows_system_volume()
        if saved_volume is None:
            saved_volume = 0.7
        self.last_volume = min(1.0, max(0.0, saved_volume))
        self.muted = settings.get("muted", False)

        pygame.mixer.init()
        pygame.mixer.music.set_volume(0.0 if self.muted else self.last_volume)

        self.tracks = []
        self.track_limit = 50
        self.current_index = None
        self.paused = False
        self.closing = False
        self.pending_download_batches = 0
        self.download_results = queue.Queue()

        self._configure_styles()
        self._load_control_images()
        self._build_ui()
        self.root.bind_all("<KeyPress>", self._handle_keyboard_shortcut)
        self.root.bind_all("<Button-1>", self._handle_click_outside_queue)
        if self.settings_error:
            self.status_label.config(text=self.settings_error, fg=ACCENT)
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.root.after(150, self._process_download_results)
        self.root.after(400, self._check_track_finished)

    def _get_settings_path(self):
        config_dir = os.environ.get("LOCALAPPDATA")
        if not config_dir:
            config_dir = os.path.join(os.path.expanduser("~"), ".config")
        return os.path.join(config_dir, "JMusicPlayer", "settings.json")

    def _load_settings(self):
        try:
            with open(self.settings_path, encoding="utf-8") as settings_file:
                settings = json.load(settings_file)
        except FileNotFoundError:
            return {}, None
        except (OSError, json.JSONDecodeError):
            return {}, "Could not read saved volume settings; using system volume"

        if not isinstance(settings, dict):
            return {}, "Could not read saved volume settings; using system volume"
        volume = settings.get("volume")
        if isinstance(volume, (int, float)) and not isinstance(volume, bool):
            settings["volume"] = min(1.0, max(0.0, float(volume)))
        else:
            settings.pop("volume", None)
        settings["muted"] = bool(settings.get("muted", False))
        return settings, None

    def _save_settings(self):
        settings_dir = os.path.dirname(self.settings_path)
        temporary_path = None
        try:
            os.makedirs(settings_dir, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                dir=settings_dir,
                prefix="settings-",
                suffix=".tmp",
                delete=False,
            ) as settings_file:
                temporary_path = settings_file.name
                json.dump(
                    {"volume": self.last_volume, "muted": self.muted},
                    settings_file,
                )
            os.replace(temporary_path, self.settings_path)
        except OSError as error:
            if hasattr(self, "status_label"):
                self.status_label.config(
                    text=f"Could not save volume settings: {error}", fg=ACCENT
                )
        finally:
            if temporary_path and os.path.exists(temporary_path):
                os.remove(temporary_path)

    def _configure_styles(self):
        style = ttk.Style()
        style.theme_use("clam")
        style.configure(
            "Music.Horizontal.TScale",
            background=BACKGROUND,
            troughcolor="#514b46",
            bordercolor=BACKGROUND,
            lightcolor=ACCENT,
            darkcolor=ACCENT,
        )
        style.configure(
            "Music.Horizontal.TProgressbar",
            background=ACCENT,
            troughcolor="#514b46",
            bordercolor=BACKGROUND,
            lightcolor=ACCENT,
            darkcolor=ACCENT,
            thickness=1,
        )
        style.configure(
            "Music.Vertical.TScrollbar",
            background=BORDER,
            troughcolor=PANEL,
            bordercolor=PANEL,
            arrowcolor=MUTED,
        )

    def _load_control_images(self):
        asset_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "asset")
        self.previous_icon = tk.PhotoImage(
            file=os.path.join(asset_dir, "Previous.png")
        ).subsample(14, 14)
        self.play_icon = tk.PhotoImage(file=os.path.join(asset_dir, "play.png")).subsample(14, 14)
        self.pause_icon = tk.PhotoImage(file=os.path.join(asset_dir, "pause.png")).subsample(14, 14)
        self.next_icon = tk.PhotoImage(file=os.path.join(asset_dir, "next.png")).subsample(14, 14)
        self.stop_icon = tk.PhotoImage(file=os.path.join(asset_dir, "stop.png")).subsample(14, 14)
        self.volume_icon = tk.PhotoImage(file=os.path.join(asset_dir, "volume.png")).subsample(20, 20)

    def _build_ui(self):
        self.root.grid_columnconfigure(0, weight=1)
        self.root.grid_rowconfigure(2, weight=1)

        top = tk.Frame(self.root, bg=BACKGROUND)
        top.grid(row=0, column=0, sticky="ew", padx=16, pady=(16, 12))
        top.grid_columnconfigure(0, weight=1)

        self.url_entry = tk.Entry(
            top,
            bg=FIELD,
            fg=TEXT,
            insertbackground=TEXT,
            relief="flat",
            font=("Segoe UI", 10),
            highlightthickness=1,
            highlightbackground=BORDER,
            highlightcolor=BORDER,
        )
        self.url_entry.insert(0, "Paste a YouTube link")
        self.url_entry.config(fg="#807872")
        self.url_entry.bind("<FocusIn>", self._clear_placeholder)
        self.url_entry.bind("<FocusOut>", self._restore_placeholder)
        self.url_entry.bind("<Return>", lambda _event: self.add_track())
        self.url_entry.grid(row=0, column=0, sticky="ew", ipady=8, padx=(0, 8))

        self.add_button = tk.Button(
            top,
            text="Add",
            command=self.add_track,
            bg=ACCENT,
            fg="#20140e",
            activebackground="#ff8059",
            activeforeground="#20140e",
            relief="flat",
            font=("Segoe UI", 10, "bold"),
            cursor="hand2",
            padx=18,
            pady=10,
            borderwidth=0,
            highlightthickness=0,
            width=7,
        )
        self.add_button.grid(row=0, column=1, sticky="ns")

        self.clear_button = tk.Button(
            top,
            text="Clear",
            command=self.clear_queue,
            bg=FIELD,
            fg=TEXT,
            activebackground=BORDER,
            activeforeground=TEXT,
            relief="flat",
            font=("Segoe UI", 10, "bold"),
            cursor="hand2",
            padx=18,
            pady=10,
            borderwidth=0,
            highlightthickness=0,
            width=7,
        )
        self.clear_button.grid(row=0, column=2, sticky="ns", padx=(8, 0))

        queue_header = tk.Frame(self.root, bg=BACKGROUND)
        queue_header.grid(row=1, column=0, sticky="ew", padx=16, pady=(0, 6))
        queue_header.grid_columnconfigure(0, weight=1)
        tk.Label(
            queue_header, text="QUEUE", bg=BACKGROUND, fg=MUTED,
            font=("Consolas", 8),
        ).grid(row=0, column=0, sticky="w")
        self.count_label = tk.Label(
            queue_header, text=f"0 / {self.track_limit} TRACKS", bg=BACKGROUND, fg=MUTED,
            font=("Consolas", 8),
        )
        self.count_label.grid(row=0, column=1, sticky="e", padx=(0, 6))
        self.limit_down_button = tk.Button(
            queue_header,
            text="-",
            command=lambda: self._change_track_limit(-50),
            bg=FIELD,
            fg=TEXT,
            activebackground=BORDER,
            activeforeground=TEXT,
            relief="flat",
            font=("Segoe UI", 8, "bold"),
            cursor="hand2",
            width=2,
            borderwidth=0,
            highlightthickness=0,
        )
        self.limit_down_button.grid(row=0, column=2, sticky="e", padx=(0, 3))
        self.limit_up_button = tk.Button(
            queue_header,
            text="+",
            command=lambda: self._change_track_limit(50),
            bg=FIELD,
            fg=TEXT,
            activebackground=BORDER,
            activeforeground=TEXT,
            relief="flat",
            font=("Segoe UI", 8, "bold"),
            cursor="hand2",
            width=2,
            borderwidth=0,
            highlightthickness=0,
        )
        self.limit_up_button.grid(row=0, column=3, sticky="e")

        queue_panel = tk.Frame(self.root, bg=PANEL)
        queue_panel.grid(row=2, column=0, sticky="nsew", padx=16)
        queue_panel.grid_columnconfigure(0, weight=1)
        queue_panel.grid_rowconfigure(0, weight=1)

        self.queue_list = tk.Listbox(
            queue_panel,
            bg=PANEL,
            fg=MUTED,
            selectbackground="#3a2a21",
            selectforeground=TEXT,
            activestyle="none",
            relief="flat",
            borderwidth=0,
            highlightthickness=0,
            font=("Segoe UI", 9),
            takefocus=True,
        )
        self.queue_list.grid(row=0, column=0, sticky="nsew", padx=(12, 0), pady=11)
        self.queue_list.bind("<Double-Button-1>", self._play_selected)

        scrollbar = ttk.Scrollbar(
            queue_panel, orient="vertical", command=self.queue_list.yview,
            style="Music.Vertical.TScrollbar",
        )
        scrollbar.grid(row=0, column=1, sticky="ns", padx=(0, 4), pady=6)
        self.queue_list.configure(yscrollcommand=scrollbar.set)
        self.empty_label = tk.Label(
            queue_panel,
            text="Your queue is empty. Paste a link above to\nbegin.",
            bg=PANEL,
            fg=MUTED,
            justify="left",
            font=("Segoe UI", 9),
        )
        self.empty_label.place(x=16, y=15)

        player = tk.Frame(self.root, bg=BACKGROUND)
        player.grid(row=3, column=0, sticky="ew", padx=16, pady=(12, 16))
        player.grid_columnconfigure(0, weight=1)

        tk.Frame(player, bg=BORDER, height=1).grid(
            row=0, column=0, columnspan=6, sticky="ew", pady=(0, 11)
        )
        self.title_label = tk.Label(
            player, text="Nothing queued", bg=BACKGROUND, fg=TEXT,
            anchor="w", font=("Segoe UI", 11, "bold"),
        )
        self.title_label.grid(row=1, column=0, columnspan=6, sticky="ew")
        self.status_label = tk.Label(
            player, text="Paste a link to begin", bg=BACKGROUND, fg=MUTED,
            anchor="w", font=("Consolas", 8),
        )
        self.status_label.grid(row=2, column=0, columnspan=5, sticky="ew", pady=(1, 10))
        self.progress_label = tk.Label(
            player, text="", bg=BACKGROUND, fg=ACCENT,
            anchor="e", font=("Consolas", 8),
        )
        self.progress_label.grid(row=2, column=5, sticky="e", pady=(1, 10))

        controls = tk.Frame(player, bg=BACKGROUND)
        controls.grid(row=3, column=0, columnspan=6, sticky="ew")
        controls.grid_columnconfigure(4, weight=1)
        self.duration_bar = ttk.Progressbar(
            controls, maximum=100, value=0, style="Music.Horizontal.TProgressbar",
        )
        self.duration_bar.grid(
            row=0, column=0, columnspan=4, sticky="ew", pady=(0, 7)
        )

        self.previous_button = self._control_button(
            controls, self.previous_track, 0, self.previous_icon
        )
        self.play_button = self._control_button(controls, self.toggle_play, 1, self.play_icon)
        self.next_button = self._control_button(controls, self.next_track, 2, self.next_icon)
        self.stop_button = self._control_button(
            controls, self.stop_and_remove_current, 3, self.stop_icon
        )
        self.stop_button.grid_configure(padx=0)

        tk.Label(
            controls, text="v2.0.1", bg=BACKGROUND, fg="#6f655c",
            font=("Consolas", 7),
        ).grid(row=1, column=4)

        tk.Label(
            controls, image=self.volume_icon, bg=BACKGROUND,
        ).grid(row=1, column=5, sticky="e", padx=(8, 4))
        self.volume = tk.DoubleVar(value=0.0 if self.muted else self.last_volume)
        volume_slider = ttk.Scale(
            controls, from_=0, to=1, variable=self.volume,
            command=self._set_volume, style="Music.Horizontal.TScale",
            length=150,
        )
        volume_slider.grid(row=1, column=6, sticky="e")

    def _control_button(self, parent, command, column, image):
        button = tk.Button(
            parent,
            command=command,
            image=image,
            width=40,
            height=40,
            bg=BACKGROUND,
            activebackground=FIELD,
            relief="raised",
            activeforeground=TEXT,
            borderwidth=0,
            highlightthickness=0,
            overrelief="raised",
            takefocus=False,
            cursor="hand2",
        )
        button.grid(row=1, column=column, padx=(0, 8))
        return button

    def _clear_placeholder(self, _event):
        if self.url_entry.get() == "Paste a YouTube link":
            self.url_entry.delete(0, tk.END)
            self.url_entry.config(fg=TEXT)

    def _restore_placeholder(self, _event):
        if not self.url_entry.get().strip():
            self.url_entry.insert(0, "Paste a YouTube link")
            self.url_entry.config(fg="#807872")

    def _is_youtube_url(self, url):
        host = (urlparse(url).hostname or "").lower()
        return host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com")

    def add_track(self):
        url = self.url_entry.get().strip()
        if url == "Paste a YouTube link" or not self._is_youtube_url(url):
            self.status_label.config(text="Enter a valid YouTube link", fg=ACCENT)
            return

        if len(self.tracks) >= self.track_limit:
            self.status_label.config(
                text="Track limit reached; increase it to add more", fg=ACCENT
            )
            return

        self.url_entry.delete(0, tk.END)
        self._restore_placeholder(None)
        self.queue_list.focus_set()
        track = {"url": url, "title": "Adding track…", "path": None, "temp_dir": None}
        self.tracks.append(track)
        self._refresh_queue()
        self.status_label.config(text="Reading link and building queue…", fg=MUTED)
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
            if self.closing:
                return
            self.download_results.put(("items", request_track, items, None))
        except Exception as error:
            if not self.closing:
                self.download_results.put(("link_error", request_track, None, str(error)))

    def _download_tracks(self, tracks):
        for track in tracks:
            if self.closing:
                return
            if self._track_index(track) is None:
                continue
            temp_dir = tempfile.mkdtemp(prefix="music_player_")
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
                    audio_path = os.path.splitext(downloader.prepare_filename(info))[0] + ".mp3"
                if self.closing:
                    shutil.rmtree(temp_dir, ignore_errors=True)
                    return
                self.download_results.put((
                    "ready", track, info.get("title", track["title"]),
                    audio_path, temp_dir, None, info.get("duration"),
                ))
            except Exception as error:
                shutil.rmtree(temp_dir, ignore_errors=True)
                if not self.closing:
                    self.download_results.put(("track_error", track, None, None, None, str(error)))
        if not self.closing:
            self.download_results.put(("batch_done", tracks))

    def _process_download_results(self):
        if self.closing:
            return
        while True:
            try:
                result = self.download_results.get_nowait()
            except queue.Empty:
                break

            result_type, track = result[:2]
            if result_type == "progress":
                if self._track_index(track) is not None:
                    self.progress_label.config(text=f"{result[2]}%")
                continue
            if result_type == "batch_done":
                self.pending_download_batches = max(0, self.pending_download_batches - 1)
                if self.pending_download_batches == 0:
                    self.progress_label.config(text="")
                continue
            if result_type == "link_error":
                error = result[3]
                track_index = self._track_index(track)
                if track_index is None:
                    continue
                self.tracks.pop(track_index)
                if self.current_index is not None and track_index < self.current_index:
                    self.current_index -= 1
                self.status_label.config(text=f"Could not add link: {error[:70]}", fg=ACCENT)
                self.progress_label.config(text="")
                self._refresh_queue()
                continue

            if result_type == "items":
                items = result[2]
                position = self._track_index(track)
                if position is None:
                    continue
                available_slots = max(0, self.track_limit - (len(self.tracks) - 1))
                queued_items = items[:available_slots]
                queued_tracks = [
                    {
                        "url": item["url"],
                        "title": item["title"],
                        "duration": item.get("duration"),
                        "path": None,
                        "temp_dir": None,
                    }
                    for item in queued_items
                ]
                self.tracks[position:position + 1] = queued_tracks
                if self.current_index is not None and position < self.current_index:
                    self.current_index += len(queued_tracks) - 1
                if queued_tracks:
                    suffix = "; track limit reached" if len(queued_tracks) < len(items) else ""
                    self.status_label.config(
                        text=f"Queued {len(queued_tracks)} track(s){suffix}; downloading…",
                        fg=MUTED,
                    )
                    self.progress_label.config(text="0%")
                    self.pending_download_batches += 1
                    threading.Thread(
                        target=self._download_tracks, args=(queued_tracks,), daemon=True
                    ).start()
                else:
                    self.status_label.config(
                        text="Track limit reached; increase it to add more", fg=ACCENT
                    )
                self._refresh_queue()
                continue

            track_index = self._track_index(track)
            if track_index is None:
                if result_type == "ready" and result[4]:
                    shutil.rmtree(result[4], ignore_errors=True)
                continue

            if result_type == "track_error":
                error = result[5]
                self.tracks.pop(track_index)
                if self.current_index is not None and track_index < self.current_index:
                    self.current_index -= 1
                self.status_label.config(text=f"Could not add track: {error[:70]}", fg=ACCENT)
            else:
                _, _, title, path, temp_dir, _, duration = result
                track.update(
                    title=title,
                    path=path,
                    temp_dir=temp_dir,
                    duration=duration or track.get("duration"),
                )
                self.status_label.config(text=f"Added: {title[:55]}", fg=MUTED)

            self._refresh_queue()
            if result_type == "ready" and self.current_index is None:
                self._play_track(track_index)

        self.root.after(150, self._process_download_results)

    def _refresh_queue(self):
        self.count_label.config(text=f"{len(self.tracks)} / {self.track_limit} TRACKS")
        self.limit_down_button.config(
            state=tk.NORMAL if self.track_limit > 50 else tk.DISABLED
        )
        self.limit_up_button.config(
            state=tk.NORMAL if self.track_limit < 300 else tk.DISABLED
        )
        self.queue_list.delete(0, tk.END)
        self.empty_label.place_forget() if self.tracks else self.empty_label.place(x=16, y=15)
        for index, track in enumerate(self.tracks):
            prefix = "♪  " if index == self.current_index else "   "
            self.queue_list.insert(tk.END, f"{prefix}{track['title']}")
            self.queue_list.itemconfigure(
                index,
                fg=ACCENT if index == self.current_index else MUTED,
            )
        if self.current_index is not None and self.current_index < len(self.tracks):
            self.queue_list.selection_set(self.current_index)
            self.queue_list.activate(self.current_index)

    def _change_track_limit(self, amount):
        self.track_limit = min(300, max(50, self.track_limit + amount))
        self._refresh_queue()

    def _track_index(self, track):
        return next(
            (index for index, queued_track in enumerate(self.tracks) if queued_track is track),
            None,
        )

    def _play_selected(self, _event=None):
        selection = self.queue_list.curselection()
        if selection:
            self._play_track(selection[0])

    def _play_track(self, index):
        if not 0 <= index < len(self.tracks):
            return
        track = self.tracks[index]
        if not track.get("path"):
            self.status_label.config(
                text=track.get("error", "Track is still being added…"),
                fg=ACCENT if track.get("error") else MUTED,
            )
            return
        try:
            pygame.mixer.music.load(track["path"])
            pygame.mixer.music.play()
        except pygame.error as error:
            self.status_label.config(text=f"Playback error: {error}", fg=ACCENT)
            return

        self.current_index = index
        self.paused = False
        self.play_button.config(image=self.pause_icon)
        self.title_label.config(text=track["title"])
        self.status_label.config(text="Now playing", fg=MUTED)
        self._update_playback_progress(0)
        self._refresh_queue()

    def toggle_play(self):
        if self.current_index is not None and self.tracks[self.current_index].get("path"):
            if self.paused:
                pygame.mixer.music.unpause()
                self.paused = False
                self.play_button.config(image=self.pause_icon)
                self.status_label.config(text="Now playing", fg=MUTED)
            elif pygame.mixer.music.get_busy():
                pygame.mixer.music.pause()
                self.paused = True
                self.play_button.config(image=self.play_icon)
                self.status_label.config(text="Paused", fg=MUTED)
            else:
                self._play_track(self.current_index)
            return

        start = self.current_index if self.current_index is not None else 0
        for index in range(start, len(self.tracks)):
            if self.tracks[index].get("path"):
                self._play_track(index)
                return
        self.status_label.config(text="Add a track to start listening", fg=MUTED)

    def next_track(self):
        if self.current_index is None:
            self.toggle_play()
            return
        for index in range(self.current_index + 1, len(self.tracks)):
            if self.tracks[index].get("path"):
                self._play_track(index)
                return
        self.status_label.config(text="No more tracks in the queue", fg=MUTED)

    def previous_track(self):
        if self.current_index is None:
            self.toggle_play()
            return
        for index in range(self.current_index - 1, -1, -1):
            if self.tracks[index].get("path"):
                self._play_track(index)
                return
        self._play_track(self.current_index)

    def _update_playback_progress(self, position=None):
        if position is None:
            position = max(0, pygame.mixer.music.get_pos() / 1000)
        duration = 0
        if self.current_index is not None and self.current_index < len(self.tracks):
            duration = self.tracks[self.current_index].get("duration") or 0
        percent = min(100, position * 100 / duration) if duration else 0
        self.duration_bar.configure(value=percent)

    def _reset_playback_progress(self):
        self.duration_bar.configure(value=0)

    def stop_and_remove_current(self):
        if self.current_index is None:
            self.status_label.config(text="No track is playing", fg=MUTED)
            return

        pygame.mixer.music.stop()
        pygame.mixer.music.unload()
        removed_track = self.tracks.pop(self.current_index)
        if removed_track.get("temp_dir"):
            shutil.rmtree(removed_track["temp_dir"], ignore_errors=True)

        self.current_index = None
        self.paused = False
        self.play_button.config(image=self.play_icon)
        self.title_label.config(text="Nothing queued")
        self.status_label.config(text="Track stopped and removed", fg=MUTED)
        self._reset_playback_progress()
        self._refresh_queue()
        for index, track in enumerate(self.tracks):
            if track.get("path"):
                self._play_track(index)
                return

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
        self.play_button.config(image=self.play_icon)
        self.title_label.config(text="Nothing queued")
        self.status_label.config(text="Queue cleared", fg=MUTED)
        self.progress_label.config(text="")
        self._reset_playback_progress()
        self._refresh_queue()

    def _check_track_finished(self):
        if self.closing:
            return
        if self.current_index is not None and not self.paused:
            self._update_playback_progress()
        if self.current_index is not None and not self.paused and not pygame.mixer.music.get_busy():
            finished_index = self.current_index
            finished_track = self.tracks.pop(finished_index)
            pygame.mixer.music.unload()
            if finished_track.get("temp_dir"):
                shutil.rmtree(finished_track["temp_dir"], ignore_errors=True)

            self.current_index = None
            self.paused = False
            self.play_button.config(image=self.play_icon)
            self.title_label.config(text="Nothing queued")
            self._reset_playback_progress()
            self._refresh_queue()
            for index in range(finished_index, len(self.tracks)):
                if self.tracks[index].get("path"):
                    self._play_track(index)
                    break
            else:
                message = "Queue finished" if not self.tracks else "Waiting for next track…"
                self.status_label.config(text=message, fg=MUTED)
        self.root.after(400, self._check_track_finished)

    def _handle_keyboard_shortcut(self, event):
        if event.widget.winfo_class() in ("Entry", "TEntry", "Text"):
            return

        shortcuts = {
            "space": self.toggle_play,
            "Right": self.next_track,
            "Left": self.previous_track,
            "equal": lambda: self._adjust_volume(0.05),
            "minus": lambda: self._adjust_volume(-0.05),
            "s": self.stop_and_remove_current,
            "S": self.stop_and_remove_current,
            "m": self._toggle_mute,
            "M": self._toggle_mute,
        }
        action = shortcuts.get(event.keysym)
        if action:
            action()
            return "break"

    def _handle_click_outside_queue(self, event):
        if event.widget is self.queue_list:
            return

        self.queue_list.selection_clear(0, tk.END)
        if (
            event.widget is not self.url_entry
            and self.root.focus_get() is self.url_entry
        ):
            self.root.focus_set()

    def _set_volume(self, value):
        volume = min(1.0, max(0.0, float(value)))
        if volume > 0:
            self.last_volume = volume
            self.muted = False
        else:
            self.muted = True
        pygame.mixer.music.set_volume(volume)
        self._save_settings()

    def _adjust_volume(self, amount):
        volume = min(1.0, max(0.0, self.last_volume + amount))
        if volume == 0:
            self.muted = True
        else:
            self.last_volume = volume
            self.muted = False
        self.volume.set(0.0 if self.muted else self.last_volume)
        pygame.mixer.music.set_volume(0.0 if self.muted else self.last_volume)
        self._save_settings()

    def _toggle_mute(self):
        self.muted = not self.muted
        volume = 0.0 if self.muted else self.last_volume
        self.volume.set(volume)
        pygame.mixer.music.set_volume(volume)
        self._save_settings()

    def close(self):
        self.closing = True
        self._save_settings()
        pygame.mixer.quit()
        for track in self.tracks:
            if track.get("temp_dir"):
                shutil.rmtree(track["temp_dir"], ignore_errors=True)
        self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    app = AutoPlayerApp(root)
    root.mainloop()
