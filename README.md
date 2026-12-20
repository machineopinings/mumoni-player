# MuMoNi Player

*Multilingual Movie Night*: watch films in any language, with subtitles in English (or 23 other
languages) made on the fly.

[![tests](https://github.com/machineopinings/mumoni-player/actions/workflows/tests.yml/badge.svg)](https://github.com/machineopinings/mumoni-player/actions/workflows/tests.yml)

![MuMoNi Player playing a film with an English subtitle; the names box lists "Fedya, Zlata", so a misheard "Fedia" is shown as "Fedya", and the detected languages are listed below the video](docs/screenshot.jpg)

## Setup

Needs a Mac (Apple Silicon recommended) with [Homebrew](https://brew.sh):

```
brew install python@3.12 ffmpeg deno
git clone https://github.com/machineopinings/mumoni-player.git && cd mumoni-player
./start.sh
```

The first `./start.sh` creates `.venv/` and installs `requirements.txt`; later runs start straight
away. Deno lets yt-dlp pass the JavaScript check some YouTube videos need.

## Use

`./start.sh` opens http://127.0.0.1:8765. Paste one of these and press **Play**:

- a file on your Mac (in Finder: select it, press ⌥⌘C to copy the path)
- a direct video link (`.mp4`, `.m3u8` …)
- a web page with a video on it, e.g. ok.ru, Rutube or YouTube

Subtitles start from wherever you're watching and fill in as you go. The thin bar under the video
shows which parts have subtitles (green) and which part is being worked on (amber); click it to jump.

- **Audio language:** *auto-detect* works line by line, so films that switch languages work. The
  status line shows what it heard (e.g. "Heard: Russian 85%, French 15%"). If you know the
  language, choosing it is a little faster and avoids misdetections on short lines.
- **Subtitle language:** English, or pick another next to the subtitles **On** button: Arabic,
  Chinese, French, German, Hebrew, Japanese, Russian, Spanish and 15 more. Switching is instant
  for lines already translated; the lines on screen are translated first, a whole film in about a
  minute. Subtitles in the film's own language are a translation back from English, not a
  transcript.
- **Subtitle model:** *medium* (default) makes subtitles about twice as fast as the film plays.
  *large-v3* translates better but may fall behind; *small* is fastest.
- **Names:** Whisper often mishears names ("Pig-Pen" as "Big Ben"). List a film's names in the
  second box and any subtitle word that sounds like one of them is spelled your way, at once.
  Below the box, the player suggests names it heard: click one, then fix its spelling. Names are
  saved with the film. They only fix names, not mistranslated words.
- **Recent** lists films you've opened and where you stopped; click one to resume, × to remove it.
  Films in your `~/Movies` folder are listed too.
- **Download .srt** saves a film's subtitles in the chosen language (with your name fixes). **Load .srt/.vtt** shows
  subtitles you already have instead.

Keys: `S` subtitles on/off · `[` / `]` move subtitles earlier/later · `←` / `→` 5 s · `F` fullscreen ·
space to play/pause.

## Watch on a TV or phone

Start it in network mode:

```
./start.sh --lan
```

It prints an address (like `http://192.168.1.20:8765`) and a 6-digit access code; the page on the
Mac shows them too, with a QR code for phones. On the TV (Samsung: the **Internet** app), open the
address, enter the code with the on-screen keypad, and pick a film. The Mac does all the work
(fetching the video and making subtitles); the TV just plays. Recent films and where you stopped
are shared between devices, so you can start on the Mac and carry on from the sofa. TV browsers
get bigger text and subtitles, and the remote's play/pause/skip buttons work.

The first time, macOS may ask whether Python may accept incoming connections: choose **Allow**.

Anyone on your Wi-Fi can reach the player in this mode, so:

- **Access code** for every device except the Mac. After 5 wrong codes, that device waits 30 s,
  then longer each time. Devices stay signed in. For a new code (which signs everyone out), delete
  `cache/lan.json`, or choose your own 6 digits with `MUMONI_CODE=…`.
- **Files:** other devices can only open video files in `~/Movies` (or the folders in
  `MUMONI_MEDIA=/path/one:/path/two`); links pointing outside don't count. Films the Mac opened
  from elsewhere show on their list as "Only on the Mac".
- **Addresses:** other devices can open internet links, but can't make the Mac fetch anything on
  your home network or the Mac itself (your router's admin page, say). Video forwarding only
  reaches the servers of the film being played.
- **Websites:** the player only answers to its own names and addresses and refuses requests from
  other websites, so a page you visit can't use it behind your back (in both modes).
- Without `--lan`, it only accepts connections from the Mac itself.

## Playback

- **Sleep:** while a film plays on any device, the Mac doesn't go to sleep (its display can still
  turn off); it may sleep again 20 minutes after playback stops. Closing the lid on battery still
  puts it to sleep.
- **Dropped connections** (a Wi-Fi blip, a slow site, an expired stream link) recover by
  themselves: the player reconnects and carries on from the same spot.
- **Sites that only let browsers in:** some sites, or filters on the way (seen with Rutube over a
  VPN), cut off connections that don't look like a web browser's. When the player sees that, it
  connects like Chrome for that film, retries the connections that still get cut off, and keeps
  them open. Such films can take 20 seconds or so to start, then play normally.
- **Overlapping lines:** when a line would still be up as the next starts, it ends early once it's
  had time to be read; the next one may appear up to half a second late for that. Genuine
  crosstalk shows both lines, stacked.

## How it works

- For a web page, yt-dlp finds the video stream. If picture and sound come separately (YouTube),
  the player uses the site's HLS playlist, which joins them; picture quality then adapts to the
  connection, up to the best the site offers.
- `server.py` pulls the audio with ffmpeg in 60-second chunks, starting with the one you're
  watching and following you if you jump. Whisper ([faster-whisper](https://github.com/SYSTRAN/faster-whisper),
  on the Apple GPU) turns the speech straight into English, whatever the language.
- It first finds the stretches of speech, including shouting over music, and gives each one to
  Whisper separately so lines aren't skipped. Phrases Whisper is known to invent over music ("To be
  continued", "Thanks for watching", …) are dropped.
- Whisper only translates into English. Other subtitle languages are translated from its English
  lines by Meta's [NLLB-200](https://huggingface.co/facebook/nllb-200-distilled-600M) translation
  model, on the Mac's processor so the GPU stays free for Whisper. Mistakes in the English carry over.
- Finished subtitles and translations are kept in `cache/`, so watching again is instant. Name
  fixes are applied when subtitles are shown or downloaded; the saved subtitles stay as Whisper
  made them.

## Notes

- **Speech models** aren't in this repo. faster-whisper downloads each one from Hugging Face the
  first time it's used: about 0.5 GB for `small`, 1.5 GB for `medium` and 3 GB for `large-v3`.
  They're kept in `~/.cache/huggingface/hub`, shared by every copy of the player and kept if you
  delete it. To see them or free space, use Hugging Face's tool (deleting a model's folder by hand
  leaves its files behind in the shared `blobs` folder):

  ```
  .venv/bin/hf cache ls
  .venv/bin/hf cache rm model/Systran/faster-whisper-large-v3
  ```

  A removed model downloads again the next time you pick it. The translation model (about
  0.6 GB) downloads the first time you pick a subtitle language other than English, and lives
  in the same place.
- **When a site stops working** (e.g. YouTube says "This video is not available"), update yt-dlp;
  fixes for site changes usually arrive within days:

  ```
  .venv/bin/pip install -U "yt-dlp[default]"
  ```

- **Not supported:** services with copy protection (Netflix, Disney+, Prime Video and the like).
  Their video is encrypted, so there's no stream to play or sound to subtitle.
- `.mkv` and `.avi` files may not play in the browser. Remux to mp4 with
  `ffmpeg -i film.mkv -c copy film.mp4` (add `-c:a aac` if the sound doesn't play).
- `PORT=…` changes the port; `MUMONI_CPU=1` makes Whisper use the CPU instead of the GPU.

## Tests

```
.venv/bin/pip install -r requirements-dev.txt
npm install --prefix tests          # optional: the older-TV-browser page check (needs Node.js)
.venv/bin/ruff check .
.venv/bin/pytest
```

They cover stream picking, cutting speech into subtitle lines, the filter for invented lines,
name fixing, subtitle translation, the subtitle cache, stream forwarding, and every network-mode
safeguard (a real player is started, and this computer's network address stands in for a TV).
They take a few seconds, use throwaway folders instead of `cache/`, and don't load a speech or
translation model. GitHub runs them on every push.

## License

MIT, see [LICENSE](LICENSE). The speech models and libraries it downloads have their own licenses
(MIT, Apache-2.0, BSD and similar); the NLLB-200 translation model is for non-commercial use
only (CC BY-NC 4.0). It's up to you to respect the terms of the sites you stream
from and the copyright of what you watch.
