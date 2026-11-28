# JMusicPlayer

A desktop YouTube audio player built with Python and Tkinter.

Paste a YouTube video or playlist link to add it to the queue. Tracks download
in the background (progress shows next to each track) and play in order.

## Run from source

Install Python with Tkinter, then install the dependencies and start the app:

```powershell
python -m pip install -r requirements.txt
python music_player.py
```

## Controls

| Key | Action |
|---|---|
| `Space` | Play / pause |
| `←` / `→` | Previous (restarts the track if more than 3 s in) / next |
| `=` or `+` / `-` | Volume up / down |
| `M` | Mute / unmute (or click the speaker icon) |
| `S` | Stop and remove the current track |
| `C` | Toggle compact mode (or click the ▴ button on the player card) |
| `Enter` / double-click | Play the selected queue track |

Drag or click the progress bar to seek. Scroll over the volume slider to
change the volume.

## Tests

```powershell
python -m unittest discover -s tests
```

## Build a Windows executable

Update yt-dlp first, since YouTube changes regularly break older versions:

```powershell
python -m pip install -U "yt-dlp[default]"
pyinstaller JMusicPlayer.spec
```

The executable is written to `dist/`.

## Patching the app

When asked to "patch the app," apply the requested changes, increment the patch
version (the `VERSION` constant in `music_player.py`, for example `v2.0.0` to
`v2.0.1`), then rebuild with `pyinstaller JMusicPlayer.spec` so
`dist/JMusicPlayer.exe` contains the updated app.
