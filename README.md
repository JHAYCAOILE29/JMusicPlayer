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
pyinstaller AutoYouTubeAudioPlayer.spec
```

The executable is written to `dist/`.
