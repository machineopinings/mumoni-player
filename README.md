# MuMoNi Player

*Multilingual Movie Night*: watch films in any language, with English subtitles made on the fly.

## Setup

Needs a Mac (Apple Silicon recommended), [Homebrew](https://brew.sh) Python 3.10 or newer, and ffmpeg:

```
brew install python@3.12 ffmpeg
git clone https://github.com/machineopinings/mumoni-player.git && cd mumoni-player
./start.sh
```

The first `./start.sh` creates `.venv/` and installs `requirements.txt`. Later runs start straight away.

## Use

`./start.sh` opens http://127.0.0.1:8765. Paste one of these and press **Play**:

- a file on your Mac (in Finder: select it, press ⌥⌘C to copy the path)
- a direct video link (`.mp4`, `.m3u8` …)
- a web page with a video on it (resolved with yt-dlp)

## How it works

- `server.py` uses ffmpeg to pull the audio in 60-second chunks. Whisper (faster-whisper,
  on the Apple GPU) then turns the speech straight into English text, whatever the language.
- It starts with the chunk you're watching and moves forward. If you jump ahead, it follows you.
  The thin bar under the video shows which parts have subtitles (green) and which part
  it's working on (amber). Click the bar to jump.
- With the default `medium` model, subtitles are made about 2× faster than real time, so they
  stay ahead of playback. `large-v3` gives better English but may not keep up; `small` is fastest.
- Before translating, the app finds stretches of speech, including shouting over music. It feeds
  each one to Whisper separately, so lines aren't skipped. It also drops phrases Whisper is
  known to invent over music ("To be continued", "Thanks for watching", …).
- Finished subtitles are cached in `cache/`, so rewatching is instant. **Download .srt** saves them.
- **Audio language:** on *auto-detect*, each line's language is detected on its own, so films that
  switch languages work. The status line shows what it heard (e.g. "Heard: Russian 85%, French 15%").
  Short lines (under 2.5 s: names, shouts) get the film's main language. If you know the language,
  choosing it is a little faster and avoids misdetections. Russian reuses subtitles made before
  auto-detect existed.
- **Recent** lists films you've opened, with where you left off; click one to resume, × to remove it.
- Already have English subtitles? Use **Load .srt/.vtt** to show those instead.

Keys: `S` subtitles on/off · `[` / `]` move subtitles 0.25 s earlier/later · `←` / `→` 5 s · `F` fullscreen · space to play/pause.

## Notes

- **Speech models** aren't in this repo. faster-whisper downloads each one from Hugging Face the
  first time it's used: about 0.5 GB for `small` (fastest), 1.5 GB for `medium` (the default) and
  3 GB for `large-v3` (best). They're kept in `~/.cache/huggingface/hub`, outside this folder, so
  they're shared by every copy of the player on your Mac and survive deleting it. To see them or
  free space, use Hugging Face's tool, which removes the actual files too (deleting a model's
  folder by hand leaves them behind in the shared `blobs` folder):

  ```
  .venv/bin/hf cache ls
  .venv/bin/hf cache rm model/Systran/faster-whisper-large-v3
  ```

  A removed model downloads again the next time you pick it.
- `.mkv` and `.avi` files may not play in the browser. Remux to mp4 with:
  `ffmpeg -i film.mkv -c copy film.mp4`. If the audio codec isn't supported, add `-c:a aac`.
- Set `MUMONI_CPU=1` to force CPU, or `PORT=…` to change the port.
- The server only listens on 127.0.0.1.

## License

MIT, see [LICENSE](LICENSE). The speech models and libraries it downloads have their own
licenses (MIT, Apache-2.0, BSD and similar). It's up to you to respect the terms of the sites you
stream from and the copyright of what you watch.
