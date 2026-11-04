# JMusicPlayer

A desktop YouTube audio player built with Python and Tkinter.

## Run from source

Install Python with Tkinter, then install the dependencies and start the app:

```powershell
python -m pip install -r requirements.txt
python music_player.py
```

Paste a YouTube link into the app to add it to the playback queue.

## Build a Windows executable

```powershell
pyinstaller JMusicPlayer.spec
```

The executable is written to `dist/`.

## Patching the app

When asked to "patch the app," apply the requested changes, increment the patch
version shown in the player controls (for example, `v2.0.0` to `v2.0.1`), then
rebuild with `pyinstaller JMusicPlayer.spec` so `dist/JMusicPlayer.exe` contains
the updated app.
