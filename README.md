# MuMoNi Player

*Multilingual Movie Night*: watch films in any language, with English subtitles made on the fly.

[![tests](https://github.com/machineopinings/mumoni-player/actions/workflows/tests.yml/badge.svg)](https://github.com/machineopinings/mumoni-player/actions/workflows/tests.yml)

![MuMoNi Player showing an English subtitle over a film, with the detected languages listed below the video](docs/screenshot.jpg)

## Setup

Needs a Mac (Apple Silicon recommended), [Homebrew](https://brew.sh) Python 3.11 or newer (3.12
recommended: yt-dlp, which keeps video sites working, no longer updates on 3.10), and ffmpeg:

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
- a web page with a video on it (resolved with yt-dlp), e.g. ok.ru or YouTube

## How it works

- For a web page, yt-dlp finds the video stream. Sites that keep picture and sound apart
  (YouTube) are played through their HLS playlist, which joins them; the picture quality adjusts
  to the connection, up to the best the site offers.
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
- **Names:** Whisper often mishears names ("Pig-Pen" as "Big Ben"). List a film's names in the second
  box and any subtitle word that sounds like one of them is spelled your way, straight away, nothing
  redone. Below the box, the player suggests names it heard (click one, then fix its spelling). The
  list is saved with the film; the saved subtitles stay as Whisper made them, and downloaded .srt
  files include the fixes. It only fixes names: a mistranslated word stays as it is.
- **Recent** lists films you've opened, with where you left off; click one to resume, × to remove it.
  Films in your `~/Movies` folder are listed too, so you can pick one without typing.
- Already have English subtitles? Use **Load .srt/.vtt** to show those instead.

Keys: `S` subtitles on/off · `[` / `]` move subtitles 0.25 s earlier/later · `←` / `→` 5 s · `F` fullscreen · space to play/pause.

## Watch on a TV or phone

Start it in network mode, on the Mac:

```
./start.sh --lan
```

It prints an address (like `http://192.168.1.20:8765`) and a 6-digit access code; the page on the
Mac shows them too, with a QR code for phones. On the TV (Samsung: the **Internet** app), open the
address, enter the code once, and pick a film. The Mac does all the work (fetching the video and
making subtitles) and the TV just plays. Recent films and where you stopped are shared between
devices, so you can start on the Mac and carry on from the sofa. TV browsers get bigger text and
subtitles, and remote play/pause/skip buttons work.

Safeguards, because anyone on your Wi-Fi can reach it in this mode:

- **Access code** for every device except the Mac itself. After 5 wrong codes, that device waits
  30 s, then longer each time. Signed-in devices stay signed in. For a new code (which signs
  everyone out), delete `cache/lan.json`, or set your own 6 digits with `MUMONI_CODE=…`. On a TV, type the code
  with the on-screen keypad (arrow buttons and OK on the remote).
- **Files:** other devices can only open video files in `~/Movies` (change with
  `MUMONI_MEDIA=/path/one:/path/two`). Links that point outside it don't count. Films the Mac
  opened from elsewhere show in their list as "Only on the Mac".
- **Addresses:** other devices can open internet links, but can't make the Mac fetch anything on
  your home network or the Mac itself (your router's admin page, say). Video forwarding only
  reaches the servers of the film being played.
- The player only answers to its own names and addresses, and refuses requests from other
  websites, so a web page you visit can't use it behind your back. This applies in normal mode too.
- Without `--lan` it only accepts connections from the Mac itself, as before.

The first time, macOS may ask whether Python may accept incoming connections: choose **Allow**.
While a film plays on any device, the player keeps the Mac from going to sleep (its display can
still turn off), and lets it sleep again 20 minutes after playback stops. Closing the lid on battery
still puts it to sleep. If the connection drops (Wi-Fi blip, slow site, expired stream link), the
player reconnects by itself and carries on from the same spot.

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
- **YouTube:** some videos need yt-dlp to solve a JavaScript check first. Install Deno
  (`brew install deno`); the solver comes with the player's packages. If you set up the player
  before this was added, run `.venv/bin/pip install -U "yt-dlp[default]"` once. If your `.venv`
  is on Python 3.10, rebuild it on 3.12 first (`rm -rf .venv`, then `./start.sh`), or pip won't
  see recent yt-dlp releases. When YouTube
  changes and videos stop working ("This video is not available"), that same command fetches
  yt-dlp's fix once it's out, usually within days.
- Set `MUMONI_CPU=1` to force CPU, or `PORT=…` to change the port.
- Without `--lan`, the server only listens on 127.0.0.1.

## Tests

```
.venv/bin/pip install -r requirements-dev.txt
npm install --prefix tests          # optional: the older-TV-browser page check (needs Node.js)
.venv/bin/ruff check .
.venv/bin/pytest
```

They cover stream picking, cutting speech into subtitle lines, the filter for invented lines,
the subtitle cache names, and every network-mode safeguard (a real player is started, and
this computer's network address stands in for a TV). They take a few seconds, use throwaway
folders instead of `cache/`, and don't load a speech model. GitHub runs them on every push.

## License

MIT, see [LICENSE](LICENSE). The speech models and libraries it downloads have their own
licenses (MIT, Apache-2.0, BSD and similar). It's up to you to respect the terms of the sites you
stream from and the copyright of what you watch.
