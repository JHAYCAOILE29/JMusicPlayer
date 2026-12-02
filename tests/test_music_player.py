import json
import os
import tempfile
import tkinter as tk
import unittest
from unittest.mock import patch

import music_player as mp


class YouTubeUrlTests(unittest.TestCase):
    def test_accepts_youtube_hosts(self):
        for url in (
            "https://www.youtube.com/watch?v=abc",
            "https://youtube.com/watch?v=abc",
            "https://m.youtube.com/watch?v=abc",
            "https://music.youtube.com/playlist?list=xyz",
            "https://youtu.be/abc",
        ):
            with self.subTest(url=url):
                self.assertTrue(mp.is_youtube_url(url))

    def test_rejects_other_hosts(self):
        for url in (
            "",
            "not a url",
            "https://evilyoutube.com/watch?v=abc",
            "https://youtube.com.evil.com/watch?v=abc",
            "https://vimeo.com/123",
        ):
            with self.subTest(url=url):
                self.assertFalse(mp.is_youtube_url(url))


class FormatTimeTests(unittest.TestCase):
    def test_formats(self):
        self.assertEqual(mp.format_time(0), "0:00")
        self.assertEqual(mp.format_time(65.9), "1:05")
        self.assertEqual(mp.format_time(3723), "1:02:03")
        self.assertEqual(mp.format_time(None), "")
        self.assertEqual(mp.format_time(-1), "")


class FriendlyErrorTests(unittest.TestCase):
    def test_strips_yt_dlp_prefixes(self):
        error = "ERROR: [youtube] dQw4w9WgXcQ: Video unavailable"
        self.assertEqual(mp.friendly_error(error), "Video unavailable")

    def test_strips_ansi_and_truncates(self):
        text = mp.friendly_error("\x1b[0;31mERROR:\x1b[0m " + "x" * 200, limit=20)
        self.assertEqual(len(text), 20)
        self.assertTrue(text.endswith("…"))
        self.assertNotIn("\x1b", text)


class SettingsTests(unittest.TestCase):
    def test_parse_clamps_and_validates(self):
        settings, error = mp.parse_settings({"volume": 3, "muted": 1})
        self.assertIsNone(error)
        self.assertEqual(settings, {"volume": 1.0, "muted": True})

    def test_parse_rejects_bad_volume(self):
        settings, error = mp.parse_settings({"volume": True})
        self.assertIsNone(error)
        self.assertNotIn("volume", settings)
        self.assertFalse(settings["muted"])

    def test_parse_rejects_non_dict(self):
        settings, error = mp.parse_settings([1, 2])
        self.assertEqual(settings, {})
        self.assertEqual(error, mp.SETTINGS_READ_ERROR)

    def test_load_missing_file(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(
                mp.load_settings(os.path.join(folder, "nope.json")), ({}, None)
            )

    def test_load_corrupt_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "settings.json")
            with open(path, "w", encoding="utf-8") as file:
                file.write("{broken")
            self.assertEqual(mp.load_settings(path), ({}, mp.SETTINGS_READ_ERROR))

    def test_save_round_trip(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "nested", "settings.json")
            self.assertIsNone(mp.save_settings(path, {"volume": 0.4, "muted": False}))
            with open(path, encoding="utf-8") as file:
                self.assertEqual(json.load(file), {"volume": 0.4, "muted": False})
            self.assertEqual(
                mp.load_settings(path), ({"volume": 0.4, "muted": False}, None)
            )
            self.assertEqual(os.listdir(os.path.dirname(path)), ["settings.json"])


class ExtractQueueItemsTests(unittest.TestCase):
    def test_unavailable_video_gives_friendly_error(self):
        with self.assertRaisesRegex(ValueError, "unavailable"):
            mp.extract_queue_items(None)

    def test_single_video(self):
        items = mp.extract_queue_items({
            "webpage_url": "https://www.youtube.com/watch?v=abc",
            "title": "Song",
            "duration": 120,
        })
        self.assertEqual(items, [{
            "url": "https://www.youtube.com/watch?v=abc",
            "title": "Song",
            "duration": 120,
        }])

    def test_flat_playlist_skips_missing_entries(self):
        items = mp.extract_queue_items({"entries": [
            {"url": "abc", "id": "abc", "title": "One"},
            None,
            {"id": "def"},
        ]})
        self.assertEqual(
            [item["url"] for item in items],
            ["https://www.youtube.com/watch?v=abc", "https://www.youtube.com/watch?v=def"],
        )
        self.assertEqual(items[1]["title"], "Adding track…")

    def test_empty_playlist(self):
        with self.assertRaisesRegex(ValueError, "No available tracks"):
            mp.extract_queue_items({"entries": [None]})


class CleanupStaleTempDirsTests(unittest.TestCase):
    def test_removes_only_old_player_folders(self):
        with tempfile.TemporaryDirectory() as root:
            old = os.path.join(root, mp.TEMP_PREFIX + "old")
            fresh = os.path.join(root, mp.TEMP_PREFIX + "fresh")
            other = os.path.join(root, "someone_else")
            for folder in (old, fresh, other):
                os.makedirs(folder)
            now = 1_000_000_000
            os.utime(old, (now - mp.STALE_TEMP_SECONDS - 10,) * 2)
            os.utime(fresh, (now - 60,) * 2)
            os.utime(other, (now - mp.STALE_TEMP_SECONDS - 10,) * 2)

            removed = mp.cleanup_stale_temp_dirs(root, now=now)

            self.assertEqual(removed, 1)
            self.assertFalse(os.path.exists(old))
            self.assertTrue(os.path.exists(fresh))
            self.assertTrue(os.path.exists(other))


class CompactModeStartupTests(unittest.TestCase):
    def test_compact_startup_sizes_window_to_player_card(self):
        with tempfile.TemporaryDirectory() as folder:
            settings_path = os.path.join(folder, "settings.json")
            mp.save_settings(settings_path, {"volume": 0.5, "muted": False, "compact": True})
            try:
                root = tk.Tk()
            except tk.TclError as error:
                self.skipTest(f"Tk display unavailable: {error}")
            try:
                root.attributes("-alpha", 0.0)
            except tk.TclError:
                pass
            with (
                patch.object(mp, "default_settings_path", return_value=settings_path),
                patch.object(mp.pygame, "mixer"),
            ):
                app = mp.AutoPlayerApp(root)
                try:
                    root.update()
                    self.assertTrue(app.compact)
                    card_height = int(app.player_card.cget("height"))
                    self.assertGreater(card_height, 100)
                    self.assertEqual(root.winfo_width(), 760)
                    self.assertEqual(root.winfo_height(), card_height + 40)
                    self.assertEqual(root.minsize()[1], card_height + 40)
                    app.toggle_compact()
                    root.update()
                    self.assertFalse(app.compact)
                    self.assertEqual(root.winfo_height(), 640)
                    app.toggle_compact()
                    root.update()
                    self.assertTrue(app.compact)
                    self.assertEqual(root.winfo_height(), card_height + 40)
                finally:
                    app.close()


if __name__ == "__main__":
    unittest.main()
