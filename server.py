#!/usr/bin/env python3
"""MuMoNi Player (Multilingual Movie Night): a local video player that overlays
English subtitles on films in any of Whisper's ~100 languages, detected line by
line or chosen in the page.

Subtitles are generated on the fly with Whisper, chunk by chunk, starting from
wherever you are watching. Runs only on 127.0.0.1 unless started with --lan, which
opens it to devices on the home network behind an access code.
"""
import hashlib
import http.cookies
import ipaddress
import json
import mimetypes
import os
import queue
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np

ROOT = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(ROOT, "static")
# Subtitles, the shared library and the access code (MUMONI_CACHE: elsewhere, e.g. for tests).
CACHE = os.path.realpath(os.environ.get("MUMONI_CACHE") or os.path.join(ROOT, "cache"))
os.makedirs(CACHE, exist_ok=True)

PORT = int(os.environ.get("PORT", "8765"))
# --lan: let other devices on the home network (a TV, a phone) use the player.
LAN = "--lan" in sys.argv[1:] or os.environ.get("MUMONI_LAN") == "1"
HOST = "0.0.0.0" if LAN else "127.0.0.1"
# Other devices may only open video files inside these folders.
MEDIA_DIRS = [os.path.realpath(os.path.expanduser(d))
              for d in (os.environ.get("MUMONI_MEDIA") or "~/Movies").split(":") if d.strip()]
VIDEO_EXT = (".mp4", ".m4v", ".mkv", ".webm", ".mov", ".avi", ".ts")
CHUNK = 60          # seconds of audio per transcription chunk
PRE, POST = 5, 10   # extra audio around each chunk so sentences crossing an edge aren't cut
SR = 16000
MEDIA_EXT = (".mp4", ".m4v", ".mkv", ".webm", ".mov", ".avi", ".ts", ".m3u8", ".mpd", ".mp3")
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"

# ---------------------------------------------------------------- whisper model

from faster_whisper.tokenizer import _LANGUAGE_CODES as LANGUAGES  # noqa: E402

_models, _model_lock, _infer_lock = {}, threading.Lock(), threading.Lock()


def get_model(name):
    with _model_lock:
        if name not in _models:
            from faster_whisper import WhisperModel
            print(f"[model] loading {name} (first time downloads it)...", flush=True)
            # Apple GPU (MPS) is ~5x faster than CPU; fall back if unavailable.
            for device, ctype in (("mps", "float16"), ("cpu", "int8")):
                if device == "mps" and (sys.platform != "darwin" or (os.environ.get("MUMONI_CPU") or os.environ.get("RUPLAYER_CPU"))):
                    continue
                try:
                    m = WhisperModel(name, device=device, compute_type=ctype,
                                     cpu_threads=os.cpu_count() or 4)
                    m.transcribe(np.zeros(SR, dtype=np.float32), language="ru", task="translate")
                    _models[name] = m
                    break
                except Exception as e:
                    print(f"[model] {device} unavailable ({e}); trying next", flush=True)
            print(f"[model] {name} ready on {device}", flush=True)
        return _models[name]


# ---------------------------------------------------------------- sources

SOURCES = {}   # sid -> dict(url|path, headers, kind)


def header_args(headers):
    if not headers:
        return []
    return ["-headers", "".join(f"{k}: {v}\r\n" for k, v in headers.items())]


def resolve(source, remote=False):
    """Turn a user-provided path / URL / web page into something playable.
    remote: the request came from another device, so only media folders and
    public internet addresses are allowed."""
    source = source.strip().strip('"').strip("'")
    if source.startswith("file://"):
        source = urllib.parse.unquote(source[7:])
    expanded = os.path.expanduser(source)
    if remote and not re.match(r"^https?://", source):
        # Checked before looking at the disk, so other devices can't probe which files exist.
        if not allowed_file(expanded):
            raise ValueError("Other devices can only open video files in " + ", ".join(pretty_dirs()))
    if os.path.isfile(expanded):
        path = os.path.abspath(expanded)
        return dict(path=path, title=os.path.basename(path), headers={}, kind="file",
                    duration=probe_duration(path, {}))

    if not re.match(r"^https?://", source):
        raise ValueError("Not a file on this computer or an http(s) URL")
    if remote and private_host(urllib.parse.urlparse(source).hostname or ""):
        raise ValueError("Other devices can't open addresses on your home network or this Mac")

    low = urllib.parse.urlparse(source).path.lower()
    if low.endswith(MEDIA_EXT):
        headers = {"User-Agent": UA}
        kind = "hls" if low.endswith(".m3u8") else "file"
        return dict(url=source, title=os.path.basename(low), headers=headers, kind=kind,
                    duration=probe_duration(source, headers, kind))

    # A web page: let yt-dlp find the actual stream.
    info, like_chrome = page_info(source)
    if info.get("_type") == "playlist" and info.get("entries"):
        info = next(iter(info["entries"]))
    f = pick_format(info) or master_playlist(info)
    if not f:
        raise ValueError("Couldn't find a playable stream on that page")
    url = f["url"]
    kind = "hls" if "m3u8" in (f.get("protocol") or "") or ".m3u8" in url else "file"
    headers = dict(f.get("http_headers") or info.get("http_headers") or {})
    headers.setdefault("User-Agent", UA)
    dur = info.get("duration") or (None if like_chrome else probe_duration(url, headers, kind))
    return dict(url=url, title=info.get("title") or source, headers=headers, kind=kind, duration=dur,
                like_chrome=like_chrome)


# Connections a site (or a filter on the way) dropped while starting: worth another try.
_CUT_OFF = re.compile(r"SSL|EOF occurred|curl: \((?:7|28|35|52|55|56)\)|Connection (?:reset|aborted|closed|refused)"
                      r"|timed out|Remote end closed|RemoteDisconnected", re.I)


def can_look_like_chrome():
    try:
        import curl_cffi  # noqa: F401
        return True
    except ImportError:
        return False


def page_info(source, tries=8):
    """yt-dlp's details of a web page's video, and whether that took connecting like
    Chrome. Some sites, or filters on the way (seen with Rutube over a VPN), cut off
    connections that don't look like a browser's, and even then drop the odd one, so
    after a cut-off it retries looking like Chrome (with curl_cffi)."""
    import yt_dlp
    from yt_dlp.networking.impersonate import ImpersonateTarget
    like_chrome = False
    for attempt in range(tries):
        opts = {"quiet": True, "no_warnings": True, "noplaylist": True}
        if like_chrome:
            opts["impersonate"] = ImpersonateTarget.from_str("chrome")
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                return ydl.extract_info(source, download=False), like_chrome
        except yt_dlp.utils.DownloadError as e:
            if not _CUT_OFF.search(str(e)) or attempt == tries - 1:
                raise
            like_chrome = like_chrome or can_look_like_chrome()
            time.sleep(0.5)


def pick_format(info):
    """Best single stream with both picture and sound, preferring a plain mp4
    (seeks well) over HLS unless HLS has a sharper picture (YouTube: a 360p file
    against 1080p HLS); then the master playlist, which also adapts to the
    connection. Sites often leave codecs unknown, so only rule out formats that
    are explicitly video-only or audio-only."""
    fmts = info.get("formats") or ([info] if info.get("url") else [])
    both = [f for f in fmts if f.get("url") and f.get("vcodec") != "none" and f.get("acodec") != "none"
            and not (f.get("protocol") or "").startswith(("http_dash", "f4m", "ism", "rtmp"))
            and "dash" not in (f.get("format_note") or "").lower()]
    progressive = [f for f in both if (f.get("protocol") or "https").startswith("http")
                   and "m3u8" not in (f.get("protocol") or "") and f.get("ext") in ("mp4", "webm", "m4v", None)]
    hls = [f for f in both if "m3u8" in (f.get("protocol") or "")]
    if progressive and hls:
        sharpest = max(f.get("height") or 0 for f in hls)
        if sharpest > (progressive[-1].get("height") or sharpest):
            return master_playlist(info) or max(hls, key=lambda f: f.get("height") or 0)
    for group in (progressive, hls, both):
        if group:
            return group[-1]  # yt-dlp lists formats worst -> best
    return None


def master_playlist(info):
    """Fallback for sites that only offer picture and sound as separate streams
    (YouTube): their HLS master playlist ties them together, and hls.js and ffmpeg
    both play it. Returns a format-like dict, or None."""
    best = {}
    for f in info.get("formats") or []:
        url = f.get("manifest_url")
        if url and "m3u8" in (f.get("protocol") or ""):
            best[url] = max(best.get(url, (-1, None))[0], f.get("height") or 0), f
    if not best:
        return None
    url, (_, f) = max(best.items(), key=lambda kv: kv[1][0])  # the playlist with the sharpest picture
    return {"url": url, "protocol": "m3u8_native", "http_headers": f.get("http_headers")}


def probe_duration(inp, headers, kind="file"):
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", *header_args(headers), *(["-f", "hls"] if kind == "hls" else []),
             "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", inp], capture_output=True, text=True, timeout=60).stdout
        return float(out.strip())
    except Exception:
        return None


def ffmpeg_input(src):
    if "path" in src:
        return src["path"]
    if src.get("like_chrome") and src.get("sid"):
        # Through the player's own stream forwarding, which connects like Chrome and
        # retries cut-offs; ffmpeg's own connections would be cut off.
        return f"http://127.0.0.1:{PORT}/proxy/{src['sid']}"
    return src["url"]


def extract_audio(src, start, length):
    cmd = ["ffmpeg", "-nostdin", "-v", "error"]
    if "url" in src:
        cmd += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5",
                *([] if src.get("like_chrome") else header_args(src["headers"]))]
    if src.get("kind") == "hls":
        cmd += ["-f", "hls"]  # playlist URLs often lack a .m3u8 extension
    cmd += ["-ss", str(start), "-i", ffmpeg_input(src), "-t", str(length),
            # aresample=async fills timestamp gaps with silence so subtitle times
            # stay locked to the video clock (gaps are common in streams).
            "-vn", "-af", "aresample=async=1:first_pts=0", "-ac", "1", "-ar", str(SR),
            "-f", "f32le", "-"]
    out = subprocess.run(cmd, capture_output=True, timeout=600)
    return np.frombuffer(out.stdout, dtype=np.float32), out.stderr.decode(errors="replace").strip()


# ---------------------------------------------------------------- subtitle shaping

def silence_cut(audio, before):
    """Sample index of the last pause in the first `before` seconds, so a chunk
    never starts mid-sentence (Whisper mistimes speech that starts abruptly)."""
    from faster_whisper.vad import VadOptions, get_speech_timestamps
    head = audio[: int((before + 1) * SR)]
    speech = get_speech_timestamps(head, VadOptions(min_silence_duration_ms=150, speech_pad_ms=50))
    limit, cut, prev_end = before * SR, 0, 0
    for sp in speech:
        if sp["start"] > limit:
            break
        if sp["start"] - prev_end >= 0.15 * SR:
            cut = (prev_end + sp["start"]) // 2
        prev_end = sp["end"]
    if prev_end <= limit and len(head) - prev_end >= 0.15 * SR:
        cut = (prev_end + min(len(head), int(limit))) // 2
    return int(cut)


MAX_CHARS, MAX_SECS = 84, 6.0  # roughly two lines of subtitle
VAD = dict(threshold=0.2, neg_threshold=0.1, min_silence_duration_ms=1000, speech_pad_ms=500)
SUBS_VERSION = 4  # bump when subtitle settings change, so old caches are redone


def speech_regions(audio, win=12.0, hop=10.0):
    """Where people are talking, in seconds. Silero VAD's verdict drifts over long
    inputs (after a minute of music it misses shouted dialogue), so run it on short
    independent windows and merge. Lenient thresholds keep speech over music."""
    from faster_whisper.vad import VadOptions, get_speech_timestamps
    opts, regs, i = VadOptions(**VAD), [], 0
    while i < len(audio):
        for r in get_speech_timestamps(audio[i:i + int(win * SR)], opts):
            regs.append([(i + r["start"]) / SR, (i + r["end"]) / SR])
        i += int(hop * SR)
    out = []
    for st, en in sorted(regs):
        if out and st <= out[-1][1] + 0.3:
            out[-1][1] = max(out[-1][1], en)
        else:
            out.append([st, en])
    return out


def speech_clips(audio, max_len=25.0, min_len=10.0):
    """Group speech into pieces that fit one Whisper window (30 s), cutting long
    stretches at the quietest moment rather than mid-word."""
    frame = SR // 10  # 100 ms
    rms = np.sqrt(np.convolve(audio.astype(np.float64) ** 2, np.ones(frame) / frame, "same"))
    out = []
    for st, en in speech_regions(audio):
        if out and en - out[-1][0] <= max_len and st - out[-1][1] < 1.0:
            out[-1][1] = en
            continue
        while en - st > max_len:
            lo, hi = int((st + min_len) * SR), int((st + max_len) * SR)
            cut = (lo + int(np.argmin(rms[lo:hi:frame // 2]) * (frame // 2))) / SR
            out.append([st, cut])
            st = cut
        out.append([st, en])
    return [(a, b) for a, b in out if b - a >= 0.3]

# Phrases Whisper invents over music/silence (it learned them from subtitle files).
JUNK = re.compile(r"(to be continued|thanks? (you )?for watching|subtitles? (by|made)|^\W*the end\W*$|"
                  r"(see you|in) (in )?the next (video|episode)|like and |end of (the )?episode|"
                  r"link to (a |the )?video|in the description|facebook|youtube|instagram|"
                  r"subscribe|продолжение следует|редактор субтитров|amara\.org)", re.I)


def hallucination(seg):
    text = seg.text.strip()
    if not text or JUNK.search(text):
        return True
    # Whisper is sure there was no speech and unsure of the words. (Kept loose:
    # shouted lines over music often score a moderate no_speech_prob.)
    return seg.no_speech_prob > 0.8 and seg.avg_logprob < -1.0


def split_segment(seg, offset):
    """Turn one Whisper segment into subtitle-sized cues using word timings."""
    words = [w for w in (seg.words or []) if w.word.strip()]
    if not words:
        return [(offset + seg.start, offset + seg.end, seg.text.strip())]
    cues, cur = [], []
    for w in words:
        cur.append(w)
        text = "".join(x.word for x in cur).strip()
        dur = cur[-1].end - cur[0].start
        punct = w.word.rstrip().endswith((".", "?", "!", ",", ";", ":"))
        if len(text) > MAX_CHARS or dur > MAX_SECS or (punct and (len(text) > 40 or dur > 3)):
            if len(text) > MAX_CHARS and len(cur) > 1:  # overflowed: move the last word on
                cur.pop()
                cues.append(cur)
                cur = [w]
            else:
                cues.append(cur)
                cur = []
    if cur:
        if cues and len("".join(x.word for x in cur).strip()) < 12:
            cues[-1] += cur   # don't leave a tiny orphan
        else:
            cues.append(cur)
    return [(offset + c[0].start, offset + c[-1].end, "".join(x.word for x in c).strip()) for c in cues]


# ---------------------------------------------------------------- names
# Whisper often mishears names ("Pig-Pen" as "Big Ben"). You list a film's names
# once; finished subtitles are then corrected wherever a word sounds like one of
# them. Whisper itself never sees the list (as a prompt it forced the words into
# unrelated lines and invented lines over music). Saved subtitles stay as Whisper
# made them; the fixes are applied when they're shown or downloaded.

NAMES_MAX = 300  # characters


def normalize_names(text):
    """ "  Charlie  Brown,Snoopy ;\n Pig-Pen" -> "Charlie Brown, Snoopy, Pig-Pen" """
    items = [re.sub(r"\s+", " ", x).strip(" .") for x in re.split(r"[,;\n]", str(text or ""))]
    out = ""
    for item in (x for x in items if x):
        nxt = f"{out}, {item}" if out else item
        if len(nxt) > NAMES_MAX:
            break
        out = nxt
    return out


_VOICED = str.maketrans("bdgvzq", "ptkfsk")


def sound_shape(text):
    """Consonant sounds, with easily misheard pairs (b/p, d/t, g/k, v/f, z/s) made
    equal and vowels dropped: "Big Ben" and "Pig-Pen" are both "pkpn"."""
    t = re.sub(r"[^a-z]", "", text.lower())
    for a, b in (("sch", "sh"), ("ph", "f"), ("ck", "k"), ("qu", "kw"), ("x", "ks"), ("c", "k")):
        t = t.replace(a, b)
    t = re.sub(r"[aeiouyw]", "", t).translate(_VOICED)
    return re.sub(r"(.)\1+", r"\1", t)


# Runs of capitalized words: "Peppermint Petty", "Big Ben", "Charlie Brown".
_CAPS = re.compile(r"\b[A-Z][a-z]*(?:['’][a-z]+)?(?:[ -][A-Z][a-z]*(?:['’][a-z]+)?)*\b")
_POSSESSIVE = re.compile(r"(['’]s)$")


def one_letter_apart(a, b):
    """True if a and b differ by at most one letter changed, added or removed."""
    a, b = a.lower(), b.lower()
    if abs(len(a) - len(b)) > 1:
        return False
    i = 0
    while i < min(len(a), len(b)) and a[i] == b[i]:
        i += 1
    return a[i + 1:] == b[i + 1:] or a[i + 1:] == b[i:] or a[i:] == b[i + 1:]


def fix_names(text, names):
    """Replace capitalized words that sound like one of `names` with its spelling.
    Only capitalized words are touched (Whisper capitalizes what it takes for a
    name), so "lousy" never turns into "Lucy". Names with fewer than three
    consonant sounds (Fedya, Lucy) sound like too many words, so those must also
    be spelled within a letter of the name ("Fedia", "Lucie")."""
    wanted = [(n, sound_shape(n)) for n in (x.strip() for x in names.split(",")) if n]
    wanted = [(n, sh) for n, sh in wanted if sh]
    if not wanted:
        return text
    exact = {n.lower() for n, _ in wanted}

    def fix_run(m):
        bits = re.split(r"([ -])", m.group(0))
        tokens, seps = bits[0::2], bits[1::2] + [""]  # seps[k] follows tokens[k]
        out, i = "", 0
        while i < len(tokens):
            hit = None
            for n, sh in wanted:
                parts = len(re.split(r"[ -]", n))
                for span in sorted({parts, 1, parts + 1}, reverse=True):
                    cand = tokens[i:i + span]
                    if len(cand) < span:
                        continue
                    tail = _POSSESSIVE.search(cand[-1])
                    joined = " ".join(cand[:-1] + [_POSSESSIVE.sub("", cand[-1])])
                    if (joined.lower() not in exact and sound_shape(joined) == sh
                            and (len(sh) >= 3 or one_letter_apart(joined, n))):
                        hit = (n + (tail.group(1) if tail else ""), span)
                        break
                if hit:
                    break
            if hit:
                out += hit[0] + seps[i + hit[1] - 1]
                i += hit[1]
            else:
                out += tokens[i] + seps[i]
                i += 1
        return out
    return _CAPS.sub(fix_run, text)


# Capitalized words that are not names.
_NOT_NAMES = set("""i i'm i'll i've i'd ok okay mr mrs ms miss mister sir madam god lord hello hi hey oh ah
wow hooray yes no mom dad mommy daddy mama papa monday tuesday wednesday thursday friday saturday sunday
january february march april may june july august september october november december christmas
english russian french german spanish""".split())


def suggest_names(segments, names="", limit=12):
    """Names Whisper seems to have heard, most frequent first, for the names box:
    capitalized words seen mid-sentence at least once and at least twice in all,
    and never written in lower case. Leaves out names already listed (or sounding
    like one)."""
    lower_words = set()
    counts, mid = {}, {}
    for _, _, text in segments:
        lower_words.update(w for w in re.findall(r"\b[a-z][a-z'’]*\b", text))
        for m in _CAPS.finditer(text):
            run = m.group(0)
            words = re.split(r"[ -]", run)
            while words and words[0].lower() in _NOT_NAMES:  # "Hello Charlie" -> "Charlie"
                words = words[1:]
            if not words:
                continue
            run = " ".join(words) if len(words) < len(re.split(r"[ -]", m.group(0))) else run
            run = _POSSESSIVE.sub("", run)
            before = text[:m.start()].rstrip(" \"'«—-–")
            at_start = not before or before[-1] in ".!?…:"
            counts[run] = counts.get(run, 0) + 1
            if not at_start:
                mid[run] = mid.get(run, 0) + 1
    listed = [x.strip() for x in names.split(",") if x.strip()]
    shapes = {sound_shape(x) for x in listed}
    listed_low = {x.lower() for x in listed}
    out = []
    for run, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
        if n < 2 or not mid.get(run) or len(run) < 3:
            continue
        if run.lower() in _NOT_NAMES or (" " not in run and run.lower() in lower_words):
            continue
        if run.lower() in listed_low or sound_shape(run) in shapes:
            continue
        out.append([run, n])
        if len(out) == limit:
            break
    return out


# ---------------------------------------------------------------- subtitle jobs

JOBS = {}
_jobs_lock = threading.Lock()


class Job:
    def __init__(self, jid, src, model, language="auto"):
        self.id, self.src, self.model, self.language = jid, src, model, language
        self.source = None  # the film as the library knows it (for its names)
        self.heard = {}  # language code -> seconds of speech, for auto mode
        self.duration = src.get("duration")
        self.total = int(-(-self.duration // CHUNK)) if self.duration else None
        self.done, self.segments = set(), []
        self.position, self.error, self.state = 0.0, None, "starting"
        self.running_chunk = None
        self.lock = threading.Lock()
        self.cache = os.path.join(CACHE, jid + ".json")
        if os.path.exists(self.cache):
            with open(self.cache) as f:
                d = json.load(f)
            self.done, self.segments = set(d["done"]), d["segments"]
            self.heard = d.get("heard", {})
        threading.Thread(target=self.run, daemon=True).start()

    def next_chunk(self):
        here = int(self.position // CHUNK)
        if self.total is None:  # unknown length (live): go in order from where we are
            i = here
            while i in self.done:
                i += 1
            return i
        for i in list(range(here, self.total)) + list(range(0, here)):
            if i not in self.done:
                return i
        return None

    def run(self):
        try:
            self.state = "loading model"
            model = get_model(self.model)
            self.state = "working"
            while True:
                with self.lock:
                    i = self.next_chunk()
                if i is None:
                    self.state = "done"
                    return
                self.running_chunk = i
                start = max(0, i * CHUNK - PRE)
                for attempt in range(3):
                    audio, err = extract_audio(self.src, start, i * CHUNK - start + CHUNK + POST)
                    if audio.size >= SR // 2 or self.total is None or i * CHUNK + 2 > self.duration:
                        break
                    if ("url" in self.src and self.src.get("sid") and not self.src.get("like_chrome")
                            and can_look_like_chrome()):
                        # The site may be cutting off ffmpeg: read through the player instead.
                        self.src["like_chrome"] = True
                        continue
                    time.sleep(2)
                else:  # audio should be there but we couldn't read it
                    last = err.splitlines()[-1] if err else "no audio"
                    raise RuntimeError(f"couldn't read audio at {i * CHUNK}s: {last}")
                if audio.size < SR // 2:
                    if self.total is None:
                        self.state = "done"
                        return
                    segs = []
                else:
                    cut = silence_cut(audio, i * CHUNK - start) if i > 0 else 0
                    audio, t0 = audio[cut:], start + cut / SR
                    segs = []
                    with _infer_lock:
                        # Transcribe each stretch of speech on its own, so Whisper
                        # always starts listening at the start of a line.
                        # A second of silence either side: Whisper skips speech that
                        # begins right at the first instant of its input.
                        pad = np.zeros(SR, dtype=np.float32)
                        parts = []
                        for cs, ce in speech_clips(audio):
                            if self.language == "auto":
                                parts += self.language_parts(model, audio, cs, ce)
                            else:
                                parts.append((cs, ce, self.language))
                        for cs, ce, lang in parts:
                            piece = np.concatenate([pad, audio[int(cs * SR):int(ce * SR)], pad])
                            result, _ = model.transcribe(
                                # English needs no translating: transcribe it as is.
                                piece, language=lang, task="transcribe" if lang == "en" else "translate",
                                beam_size=5, vad_filter=False, condition_on_previous_text=False,
                                word_timestamps=True)
                            segs += [p for seg in result if not hallucination(seg)
                                     for p in split_segment(seg, t0 + cs - 1.0)]
                self.merge(i, segs)
        except Exception as e:  # noqa
            self.error, self.state = str(e), "error"
            print("[job error]", e, file=sys.stderr, flush=True)
        finally:
            self.running_chunk = None

    def language_parts(self, model, audio, cs, ce):
        """Split one piece of speech wherever the spoken language changes.
        Each line (speech between short pauses) is detected on its own; lines too
        short or unclear to judge (a shout, a laugh) take a neighbour's language,
        or the film's main one. Returns [(start, end, language)] in seconds."""
        from faster_whisper.vad import VadOptions, get_speech_timestamps
        clip = audio[int(cs * SR):int(ce * SR)]
        opts = VadOptions(threshold=0.2, neg_threshold=0.1, min_silence_duration_ms=250, speech_pad_ms=100)
        lines = [(r["start"] / SR, r["end"] / SR) for r in get_speech_timestamps(clip, opts)]
        lines = lines or [(0.0, len(clip) / SR)]
        main = max(self.heard, key=self.heard.get) if self.heard else None
        labels = []
        for a, b in lines:
            code = None
            if b - a >= 2.5:  # shorter lines can't be judged reliably
                code, prob, _ = model.detect_language(clip[int(a * SR):int(b * SR)])
                # Switching away from the film's main language needs stronger
                # evidence: short lines (names, songs, shouts) are easily misheard.
                switch = main is not None and code != main
                if prob >= (0.85 if switch else 0.6):
                    with self.lock:
                        self.heard[code] = round(self.heard.get(code, 0) + (b - a), 1)
                else:
                    code = None
            labels.append(code)
        if main is None and self.heard:
            main = max(self.heard, key=self.heard.get)
        # Unclear lines: the film's main language, else a neighbouring line's.
        for k in range(len(labels)):
            if labels[k] is None:
                labels[k] = main or (labels[k - 1] if k > 0 else None)
        nxt = next((x for x in labels if x), None)
        labels = [x or nxt or model.detect_language(clip)[0] for x in labels]
        parts = []
        for k, ((a, b), lang) in enumerate(zip(lines, labels)):
            # Boundaries sit halfway through the pause between lines.
            start = 0.0 if k == 0 else (lines[k - 1][1] + a) / 2
            end = len(clip) / SR if k == len(lines) - 1 else (b + lines[k + 1][0]) / 2
            if parts and parts[-1][2] == lang:
                parts[-1][1] = cs + end
            else:
                parts.append([cs + start, cs + end, lang])
        return [tuple(p) for p in parts]

    def merge(self, i, segs):
        lo, hi = i * CHUNK, (i + 1) * CHUNK
        with self.lock:
            for s, e, t in segs:
                mid = (s + e) / 2
                owner = i if lo <= mid < hi else (i - 1 if mid < lo else i + 1)
                # Keep sentences centred in this chunk; near the edges also fill gaps
                # next to a neighbour that already finished (dedup happens below).
                if not t or (owner != i and (owner not in self.done or abs(mid - (lo if mid < lo else hi)) > PRE)):
                    continue
                s, e = max(0.0, s), min(e, s + 7)
                clash = any(min(e, b) - max(s, a) > 0.5 * (e - s) for a, b, _ in self.segments)
                if not clash:
                    self.segments.append([round(s, 2), round(e, 2), t])
            self.segments.sort()
            self.done.add(i)
            tmp = self.cache + ".tmp"
            with open(tmp, "w") as f:
                json.dump({"done": sorted(self.done), "segments": self.segments,
                           "heard": self.heard}, f)
            os.replace(tmp, self.cache)

    def status(self):
        with self.lock:
            return dict(state=self.state, error=self.error, chunk=CHUNK, total=self.total,
                        done=sorted(self.done), working_on=self.running_chunk,
                        language=self.language, heard=dict(self.heard),
                        segments=list(self.segments))


# ---------------------------------------------------------------- translation

# Subtitle languages besides English: code -> (name, NLLB-200 code). Whisper only
# translates into English, so other languages are translated from its English lines.
SUB_LANGS = {
    "ar": ("Arabic", "arb_Arab"), "zh": ("Chinese", "zho_Hans"), "cs": ("Czech", "ces_Latn"),
    "nl": ("Dutch", "nld_Latn"), "fr": ("French", "fra_Latn"), "de": ("German", "deu_Latn"),
    "el": ("Greek", "ell_Grek"), "he": ("Hebrew", "heb_Hebr"), "hi": ("Hindi", "hin_Deva"),
    "hu": ("Hungarian", "hun_Latn"), "id": ("Indonesian", "ind_Latn"), "it": ("Italian", "ita_Latn"),
    "ja": ("Japanese", "jpn_Jpan"), "ko": ("Korean", "kor_Hang"), "pl": ("Polish", "pol_Latn"),
    "pt": ("Portuguese", "por_Latn"), "ro": ("Romanian", "ron_Latn"), "ru": ("Russian", "rus_Cyrl"),
    "es": ("Spanish", "spa_Latn"), "sv": ("Swedish", "swe_Latn"), "tr": ("Turkish", "tur_Latn"),
    "uk": ("Ukrainian", "ukr_Cyrl"), "vi": ("Vietnamese", "vie_Latn"),
}
# Meta's NLLB-200 (distilled 600M), converted for CTranslate2 (the engine faster-whisper
# uses), pinned to exact revisions. About 0.6 GB, downloaded on first use.
MT_MODEL = ("JustFrederik/nllb-200-distilled-600M-ct2-int8", "302d78f00e6fdb50a1064059df7c392b735e9d05")
MT_TOKENIZER = ("facebook/nllb-200-distilled-600M", "f8d333a098d19b4fd9a8b18f94170487ad3f821d")
_mt, _mt_lock, _mt_run_lock = None, threading.Lock(), threading.Lock()


def get_translator():
    global _mt
    with _mt_lock:
        if _mt is None:
            import ctranslate2
            from huggingface_hub import hf_hub_download, snapshot_download
            from tokenizers import Tokenizer
            print("[translate] loading NLLB-200 (first time downloads it, about 0.6 GB)...", flush=True)
            path = snapshot_download(MT_MODEL[0], revision=MT_MODEL[1],
                                     allow_patterns=["model.bin", "config.json", "shared_vocabulary.txt"])
            tok = Tokenizer.from_file(hf_hub_download(MT_TOKENIZER[0], "tokenizer.json", revision=MT_TOKENIZER[1]))
            # On the CPU, leaving the Apple GPU to Whisper; a line takes a fraction of a second.
            _mt = (ctranslate2.Translator(path, device="cpu", compute_type="int8",
                                          intra_threads=max(2, (os.cpu_count() or 4) // 2)), tok)
            print("[translate] ready", flush=True)
        return _mt


def translate_lines(lines, lang):
    """English subtitle lines in another language (a SUB_LANGS code)."""
    tr, tok = get_translator()
    src = [["eng_Latn"] + tok.encode(t, add_special_tokens=False).tokens + ["</s>"] for t in lines]
    with _mt_run_lock:
        res = tr.translate_batch(src, target_prefix=[[SUB_LANGS[lang][1]]] * len(src), beam_size=4,
                                 max_decoding_length=256, max_batch_size=16)
    return [tok.decode([tok.token_to_id(x) for x in r.hypotheses[0][1:]]).strip() for r in res]


TRANSLATIONS, _tr_lock = {}, threading.Lock()


class Translation:
    """A film's subtitles in another language, translated from its English lines in
    the background (the lines nearest the viewer first) and kept in cache/. Lines are
    looked up by their English text, so a name fix only redoes the lines it changed."""
    IDLE = 120  # seconds without anyone asking before the background work stops

    def __init__(self, job, lang):
        self.job, self.lang = job, lang
        self.cache = os.path.join(CACHE, f"{job.id}.{lang}.json")
        self.done, self.todo, self.error = {}, [], None
        if os.path.exists(self.cache):
            try:
                with open(self.cache) as f:
                    self.done = json.load(f)
            except (OSError, ValueError):
                pass
        self.lock, self.wake, self.seen = threading.Lock(), threading.Event(), time.time()
        threading.Thread(target=self.run, daemon=True).start()

    def lines(self, segments):
        """The translated lines so far, and how many are still waiting."""
        self.seen = time.time()
        with self.lock:
            out = [[a, b, self.done[t]] for a, b, t in segments if t in self.done]
            self.todo = [x for x in segments if x[2] not in self.done]
            waiting = len(self.todo)
        if waiting:
            self.wake.set()
        return out, waiting

    def all_lines(self, segments):
        """Every line translated, waiting for the rest if need be (for downloads)."""
        with self.lock:
            missing = list(dict.fromkeys(t for _, _, t in segments if t not in self.done))
        for k in range(0, len(missing), 32):
            self.add(missing[k:k + 32], translate_lines(missing[k:k + 32], self.lang))
        return self.lines(segments)[0]

    def add(self, english, translated):
        with self.lock:
            self.done.update(zip(english, translated))
            self.todo = [x for x in self.todo if x[2] not in self.done]
            tmp = self.cache + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.done, f, ensure_ascii=False)
            os.replace(tmp, self.cache)

    def run(self):
        while time.time() - self.seen < self.IDLE:
            if not self.wake.wait(5):
                continue
            self.wake.clear()
            pos = self.job.position
            with self.lock:  # what's on screen now and just ahead first
                todo = sorted(self.todo, key=lambda x: (x[1] < pos - 5, abs(x[0] - pos)))
            batch = list(dict.fromkeys(t for _, _, t in todo))[:16]
            if not batch:
                continue
            try:
                self.add(batch, translate_lines(batch, self.lang))
                self.error = None
            except Exception as e:  # noqa
                self.error = str(e)
                print("[translate error]", e, file=sys.stderr, flush=True)
                time.sleep(10)
            self.wake.set()
        with _tr_lock:
            if TRANSLATIONS.get((self.job.id, self.lang)) is self:
                del TRANSLATIONS[(self.job.id, self.lang)]


def get_translation(job, lang):
    with _tr_lock:
        t = TRANSLATIONS.get((job.id, lang))
        if t is None:
            t = TRANSLATIONS[(job.id, lang)] = Translation(job, lang)
        t.seen = time.time()
        return t


def job_id(source_key, model, language):
    """Name of a film's subtitle cache. Russian keeps the key it had before languages
    were selectable, so subtitles made back then are still found."""
    lang_key = "" if language == "ru" else f"|{language}"
    return hashlib.sha1(f"{source_key}|{model}|v{SUBS_VERSION}{lang_key}".encode()).hexdigest()[:16]


def get_job(src, source_key, model, language):
    jid = job_id(source_key, model, language)
    with _jobs_lock:
        job = JOBS.get(jid)
        if job is None or job.state == "error":
            job = JOBS[jid] = Job(jid, src, model, language)
        else:
            job.src = src  # stream URLs expire; keep the fresh one
    return job


def ts(t, sep):
    h, r = divmod(t, 3600)
    m, s = divmod(r, 60)
    return f"{int(h):02d}:{int(m):02d}:{int(s):02d}{sep}{int(round((s % 1) * 1000)) % 1000:03d}"


def to_srt(segs):
    return "\n".join(f"{n}\n{ts(s, ',')} --> {ts(e, ',')}\n{t}\n" for n, (s, e, t) in enumerate(segs, 1))


def to_vtt(segs):
    return "WEBVTT\n\n" + "\n".join(f"{ts(s, '.')} --> {ts(e, '.')}\n{t}\n" for s, e, t in segs)


# ---------------------------------------------------------------- network mode safeguards

LAN_FILE = os.path.join(CACHE, "lan.json")   # access code + signed-in devices (git-ignored)
_lan_lock = threading.Lock()
_failures = {}  # device address -> (wrong codes in a row, blocked until)


def lan_state():
    """The access code and signed-in devices, kept across restarts so the TV
    stays signed in. Delete cache/lan.json (or set MUMONI_CODE) for a new code."""
    with _lan_lock:
        try:
            with open(LAN_FILE) as f:
                d = json.load(f)
        except (OSError, ValueError):
            d = {}
        changed = False
        want = os.environ.get("MUMONI_CODE")
        if want and not re.match(r"^\d{6}$", want):
            sys.exit("MUMONI_CODE must be 6 digits (the sign-in keypad expects six).")
        if want and d.get("code") != want:
            d, changed = {"code": want, "sessions": []}, True
        if not d.get("code"):
            d, changed = {"code": f"{secrets.randbelow(10 ** 6):06d}", "sessions": []}, True
        if changed:
            _write_private(LAN_FILE, d)
        return d


def _write_private(path, data):
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def add_session():
    token = secrets.token_urlsafe(32)
    d = lan_state()
    with _lan_lock:
        d["sessions"] = (d.get("sessions") or [])[-49:] + [token]
        _write_private(LAN_FILE, d)
    return token


def private_host(host):
    """True if a host name points at this Mac or the local network. Other devices
    must not be able to make the Mac fetch those (the router's admin page, say)."""
    try:
        infos = socket.getaddrinfo(host, None)
    except (socket.gaierror, UnicodeError):
        return True  # can't tell: refuse
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                or ip.is_multicast or ip.is_unspecified):
            return True
    return False


def allowed_file(path):
    real = os.path.realpath(path)  # follows links, so a link can't point outside
    return real.lower().endswith(VIDEO_EXT) and any(
        real.startswith(d + os.sep) for d in MEDIA_DIRS)


def pretty_dirs():
    home = os.path.expanduser("~")
    return [("~" + d[len(home):]) if d.startswith(home) else d for d in MEDIA_DIRS]


def lan_address():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))  # picks the network interface; sends nothing
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return None


def mdns_name():
    try:
        name = subprocess.run(["scutil", "--get", "LocalHostName"], capture_output=True,
                              text=True, timeout=5).stdout.strip()
        return name + ".local" if name else None
    except Exception:
        return None


MDNS = mdns_name()


class _NoPrivateRedirect(urllib.request.HTTPRedirectHandler):
    """Stream forwarding for other devices must not be redirected into the home network."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if getattr(req, "block_private", False) and private_host(urllib.parse.urlparse(newurl).hostname or ""):
            raise urllib.error.HTTPError(newurl, 403, "redirect to a private address refused", headers, fp)
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            new.block_private = getattr(req, "block_private", False)
        return new


_opener = urllib.request.build_opener(_NoPrivateRedirect)


class _ChromeResponse:
    """A curl_cffi answer, read the way stream forwarding reads urllib's."""

    def __init__(self, r, session, pool):
        self.r, self.status, self._session, self._pool = r, r.status_code, session, pool
        self._body = memoryview(r.content)
        self.headers = {k: v for k, v in r.headers.items()}
        if any(k.lower() == "content-encoding" for k in self.headers):
            # curl unpacks compressed answers, so the size the server gave no longer fits.
            self.headers = {k: v for k, v in self.headers.items()
                            if k.lower() not in ("content-length", "content-encoding")}
        self.headers = _Headers(self.headers)

    def geturl(self):
        return str(self.r.url)

    def read(self, n=-1):
        n = len(self._body) if n < 0 else n
        out, self._body = bytes(self._body[:n]), self._body[n:]
        return out

    def close(self):
        if self._session is not None:
            self._pool.put(self._session)  # its connection stays open for the next piece
            self._session = None


class _Headers(dict):
    def get(self, key, default=None):
        return next((v for k, v in self.items() if k.lower() == key.lower()), default)

    def __getitem__(self, key):
        v = self.get(key)
        if v is None:
            raise KeyError(key)
        return v


CHROME_PIECE = 16 << 20  # bytes asked for at a time when the browser asks "from here to the end"


def open_like_chrome(src, url, headers, method, block_private):
    """Fetch for stream forwarding, connecting like Chrome (for films whose site
    needed that). Where that's needed, new connections are what get cut off, while
    an open one keeps working, so each answer is fetched whole on a kept-open
    connection (curl_cffi opens a new one for every streamed answer); open-ended
    ranges are asked for a piece at a time, which browsers and ffmpeg handle.
    Follows redirects itself, so none lead into the home network when another
    device asked."""
    from curl_cffi import requests as curl
    pool = src.setdefault("sessions", queue.SimpleQueue())
    try:
        session = pool.get_nowait()
    except queue.Empty:
        # One connection whatever thread asks: the pool lends a session to one request at a time.
        session = curl.Session(impersonate="chrome", use_thread_local_curl=False)
    headers = {k: v for k, v in headers.items() if k.lower() != "user-agent"}  # Chrome's own
    m = re.fullmatch(r"bytes=(\d+)-", headers.get("Range", ""))
    if m:
        headers["Range"] = f"bytes={m.group(1)}-{int(m.group(1)) + CHROME_PIECE - 1}"
    try:
        for _ in range(6):
            r = session.request(method, url, headers=headers, timeout=60, allow_redirects=False)
            nxt = r.headers.get("Location") if r.status_code in (301, 302, 303, 307, 308) else None
            if not nxt:
                return _ChromeResponse(r, session, pool)
            r.close()
            url = urllib.parse.urljoin(url, nxt)
            if block_private and private_host(urllib.parse.urlparse(url).hostname or ""):
                raise PermissionError("redirect to a private address refused")
        raise ConnectionError("too many redirects")
    except BaseException:
        pool.put(session)
        raise


def list_media_files(limit=300):
    """Video files in the media folders, newest first, for picking on a TV."""
    out = []
    for root_dir in MEDIA_DIRS:
        for dirpath, dirnames, filenames in os.walk(root_dir):
            dirnames[:] = [x for x in dirnames if not x.startswith(".")]
            if dirpath[len(root_dir):].count(os.sep) >= 3:
                dirnames[:] = []
            for fn in filenames:
                p = os.path.join(dirpath, fn)
                if fn.startswith(".") or not allowed_file(p):
                    continue
                try:
                    out.append(dict(path=p, name=fn, mtime=os.path.getmtime(p)))
                except OSError:
                    pass
    out.sort(key=lambda x: -x["mtime"])
    return out[:limit]


# ---------------------------------------------------------------- keeping the Mac awake

class KeepAwake:
    """While a film is playing on any device, stop the Mac from idle-sleeping (its
    display may still turn off). Watching on a TV isn't activity on the Mac, so
    without this it falls asleep mid-film and the TV's stream stops. Lets go
    GRACE seconds after the last sign of playback, so a pause doesn't hold it forever."""
    GRACE = 20 * 60

    def __init__(self, command=None):
        if command is None and shutil.which("caffeinate"):
            # -i: no idle sleep; -w: also end if this server stops.
            command = ["caffeinate", "-i", "-w", str(os.getpid())]
        self.command, self.last, self.proc = command, 0.0, None
        self.lock = threading.Lock()

    def touch(self):
        self.last = time.time()
        self.tick()

    def tick(self, now=None):
        now = time.time() if now is None else now
        with self.lock:
            want = bool(self.command) and now - self.last < self.GRACE
            running = self.proc is not None and self.proc.poll() is None
            if want and not running:
                self.proc = subprocess.Popen(self.command, stdin=subprocess.DEVNULL,
                                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                print("[awake] a film is playing: keeping the Mac awake (the display can still turn off)",
                      flush=True)
            elif running and not want:
                self.stop()
                print("[awake] nothing playing for a while: the Mac may sleep again", flush=True)

    def stop(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None

    def watch(self):
        while True:
            time.sleep(30)
            self.tick()


AWAKE = KeepAwake()


# ---------------------------------------------------------------- shared library
# Recent films and where you stopped, kept by the server so every device sees the
# same list: start on the Mac, carry on from the TV.

LIBRARY = os.path.join(CACHE, "library.json")
_lib_lock = threading.Lock()


def lib_load():
    try:
        with open(LIBRARY) as f:
            d = json.load(f)
        return {"recent": list(d.get("recent") or []), "pos": dict(d.get("pos") or {})}
    except (OSError, ValueError):
        return {"recent": [], "pos": {}}


def lib_update(fn):
    with _lib_lock:
        d = lib_load()
        fn(d)
        d["recent"] = d["recent"][:30]
        tmp = LIBRARY + ".tmp"
        with open(tmp, "w") as f:
            json.dump(d, f)
        os.replace(tmp, LIBRARY)
        return d


def lib_touch(source, title, duration, names=None):
    def f(d):
        old = next((x for x in d["recent"] if x["source"] == source), {})
        new = {**old, "source": source, "title": title, "duration": duration or old.get("duration")}
        if names is not None:
            new["names"] = names
        if not new.get("names"):
            new.pop("names", None)
        d["recent"] = [new] + [x for x in d["recent"] if x["source"] != source]
    lib_update(f)


def film_names(source):
    """The names listed for a film in the names box ("" if none)."""
    return next((x.get("names", "") for x in lib_load()["recent"] if x["source"] == source), "")


def set_film_names(source, names):
    def f(d):
        for x in d["recent"]:
            if x["source"] == source:
                if names:
                    x["names"] = names
                else:
                    x.pop("names", None)
    lib_update(f)


def is_local_file_source(source):
    return not re.match(r"^https?://", source)


# ---------------------------------------------------------------- http

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        if "/api/" in self.path and "/position" not in self.path and "/api/job/" not in self.path:
            sys.stderr.write("[http] " + fmt % args + "\n")

    def send(self, code, body=b"", ctype="application/json", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def body_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 256 * 1024:
            raise ValueError("request too large")
        return json.loads(self.rfile.read(n) or b"{}")

    # -- who is asking
    def is_local(self):
        return self.client_address[0] in ("127.0.0.1", "::1", "::ffff:127.0.0.1")

    def host_ok(self):
        """Only answer to this machine's own names and IP addresses. Stops a web page
        from reaching the player through a look-alike domain (DNS rebinding)."""
        m = re.match(r"^\[?([^\]]+?)\]?(?::\d+)?$", (self.headers.get("Host") or "").strip())
        host = m.group(1).lower() if m else ""
        if host == "localhost" or (MDNS and host == MDNS.lower()):
            return True
        try:
            ipaddress.ip_address(host)
            return True
        except ValueError:
            return False

    def signed_in(self):
        if self.is_local():
            return True
        c = http.cookies.SimpleCookie()
        try:
            c.load(self.headers.get("Cookie") or "")
        except http.cookies.CookieError:
            return False
        tok = c.get("mumoni")
        return bool(tok) and any(secrets.compare_digest(tok.value, s) for s in lan_state().get("sessions", []))

    def refused(self, path):
        """Safeguards in front of every request. Returns True if it was answered."""
        if not self.host_ok():
            self.send(403, {"error": "unexpected Host"})
            return True
        if self.command == "POST":  # no requests from other websites
            origin = self.headers.get("Origin")
            if origin and urllib.parse.urlparse(origin).netloc.lower() != (self.headers.get("Host") or "").lower():
                self.send(403, {"error": "cross-site request refused"})
                return True
        if not self.is_local() and not LAN:
            self.send(403, {"error": "network mode is off"})
            return True
        if self.signed_in():
            if re.match(r"^/login\d+$", path):  # see below; already signed in
                self.send(302, "", "text/plain", {"Location": "/"})
                return True
            return False
        if path in ("/login", "/static/login.html") or (self.command == "POST" and path == "/api/login"):
            return False
        if re.match(r"^/login\d+$", path):
            # A TV remote's number buttons typed the code into the address bar
            # (".../login123456"). Back to the sign-in page, with a hint. The code is
            # never accepted from the address, so it doesn't end up in history.
            self.send(302, "", "text/plain", {"Location": "/login?typed=1"})
        elif self.command in ("GET", "HEAD") and not path.startswith(("/api/", "/media/", "/proxy/")):
            self.send(302, "", "text/plain", {"Location": "/login"})  # any page: sign in first
        else:
            self.send(401, {"error": "access code needed"})
        return True

    def login(self):
        ip, now = self.client_address[0], time.time()
        wrong, until = _failures.get(ip, (0, 0))
        if now < until:
            return self.send(429, {"error": f"Too many wrong codes. Try again in {int(until - now) + 1} seconds."})
        code = str(self.body_json().get("code", "")).strip()
        if secrets.compare_digest(code.encode(), lan_state()["code"].encode()):
            _failures.pop(ip, None)
            return self.send(200, {"ok": True}, extra={"Set-Cookie":
                f"mumoni={add_session()}; Path=/; HttpOnly; SameSite=Strict; Max-Age={180 * 86400}"})
        wrong += 1
        # After 5 wrong codes, wait 30 s, then 1 min, 2 min... (at most an hour).
        _failures[ip] = (wrong, now + min(3600, 30 * 2 ** (wrong - 5)) if wrong >= 5 else 0)
        self.send(403, {"error": "Wrong code"})

    def library(self):
        d, remote = lib_load(), not self.is_local()
        recent = []
        for x in d["recent"]:
            item = {**x, "pos": d["pos"].get(x["source"], 0)}
            if remote and is_local_file_source(x["source"]) and not allowed_file(x["source"]):
                # Opened on the Mac from outside the media folders: show it, but not where it is.
                item.update(source="", locked=True)
                item.pop("names", None)
            recent.append(item)
        files = [dict(path=f["path"], name=f["name"], pos=d["pos"].get(f["path"], 0))
                 for f in list_media_files()]
        return self.send(200, {"recent": recent, "files": files, "media_dirs": pretty_dirs()})

    def info(self):
        local = self.is_local()
        port = PORT
        urls = []
        if LAN:
            ip = lan_address()
            if ip:
                urls.append(f"http://{ip}:{port}")
            if MDNS:
                urls.append(f"http://{MDNS}:{port}")
        return self.send(200, dict(lan=LAN, is_local=local, urls=urls, media_dirs=pretty_dirs(),
                                   sub_langs=sorted([c, n] for c, (n, _) in SUB_LANGS.items()),
                                   code=lan_state()["code"] if (local and LAN) else None))

    # -- routes
    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        try:
            if self.refused(u.path):
                return
            if u.path in ("/", "/index.html"):
                return self.static("index.html")
            if u.path == "/login":
                return self.static("login.html")
            if u.path == "/api/library":
                return self.library()
            if u.path == "/api/info":
                return self.info()
            if u.path.startswith("/static/"):
                return self.static(u.path[len("/static/"):])
            m = re.match(r"^/api/job/(\w+)(?:/subs\.(srt|vtt))?$", u.path)
            if m:
                job = JOBS.get(m.group(1))
                if not job:
                    return self.send(404, {"error": "no such job"})
                st = job.status()
                names = film_names(job.source) if job.source else ""
                raw = st["segments"]
                st["segments"] = [[a, b, fix_names(t, names)] for a, b, t in raw]
                subs = q.get("subs", ["en"])[0]
                subs = subs if subs in SUB_LANGS else "en"
                st["subs"], st["translating"], st["translate_error"] = subs, 0, None
                if subs != "en":
                    tr = get_translation(job, subs)
                    if m.group(2):
                        try:
                            st["segments"] = tr.all_lines(st["segments"])
                        except Exception as e:  # noqa
                            return self.send(500, {"error": f"couldn't translate: {e}"})
                    else:
                        st["segments"], st["translating"] = tr.lines(st["segments"])
                        st["translate_error"], st["translate_loading"] = tr.error, _mt is None
                if m.group(2):
                    body = to_srt(st["segments"]) if m.group(2) == "srt" else to_vtt(st["segments"])
                    return self.send(200, body, "text/plain; charset=utf-8", {
                        "Content-Disposition": f'attachment; filename="subtitles_{subs}.{m.group(2)}"'})
                st["names"], st["suggested_names"] = names, suggest_names(raw, names)
                return self.send(200, st)
            m = re.match(r"^/media/(\w+)$", u.path)
            if m and m.group(1) in SOURCES and "path" in SOURCES[m.group(1)]:
                path = SOURCES[m.group(1)]["path"]
                if not self.is_local() and not allowed_file(path):
                    return self.send(403, {"error": "Other devices can only play files in " + ", ".join(pretty_dirs())})
                return self.serve_file(path)
            m = re.match(r"^/proxy/(\w+)$", u.path)
            if m and m.group(1) in SOURCES:
                return self.proxy(SOURCES[m.group(1)], m.group(1), q.get("u", [None])[0])
            if not u.path.startswith(("/api/", "/media/", "/proxy/", "/static/")):
                return self.send(302, "", "text/plain", {"Location": "/"})  # unknown page: the player
            self.send(404, {"error": "not found"})
        except (BrokenPipeError, ConnectionResetError):
            pass

    do_HEAD = do_GET

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        try:
            if self.refused(u.path):
                return
            try:
                return self.post(u)
            except ValueError as e:
                return self.send(400, {"error": str(e)})
        except (BrokenPipeError, ConnectionResetError):
            pass

    def post(self, u):
        if u.path == "/api/login":
            return self.login()
        if u.path == "/api/position":
            d = self.body_json()
            source, t = str(d.get("source") or ""), float(d.get("t") or 0)
            if source:
                AWAKE.touch()  # sent every 10 s while playing, on any device
                lib_update(lambda lib: lib["pos"].__setitem__(source, int(t)))
            return self.send(200, {"ok": True})
        if u.path == "/api/names":  # the names box changed: fixes apply at once, nothing is redone
            d = self.body_json()
            source, names = str(d.get("source") or ""), normalize_names(d.get("names"))
            set_film_names(source, names)
            return self.send(200, {"names": names})
        if u.path == "/api/library/remove":
            source = str(self.body_json().get("source") or "")
            lib_update(lambda lib: (lib.__setitem__("recent", [x for x in lib["recent"] if x["source"] != source]),
                                    lib["pos"].pop(source, None)))
            return self.send(200, {"ok": True})
        if u.path == "/api/library/import":  # one-time move of this Mac's browser-saved list
            if not self.is_local():
                return self.send(403, {"error": "only from this Mac"})
            d = self.body_json()
            def merge(lib):
                have = {x["source"] for x in lib["recent"]}
                lib["recent"] += [dict(source=x["source"], title=x.get("title") or x["source"],
                                       duration=x.get("duration"))
                                  for x in (d.get("recent") or []) if x.get("source") and x["source"] not in have]
                for k, v in (d.get("pos") or {}).items():
                    lib["pos"].setdefault(k, int(v or 0))
            lib_update(merge)
            return self.send(200, {"ok": True})
        if u.path == "/api/open":
            d = self.body_json()
            remote = not self.is_local()
            try:
                src = resolve(d.get("source", ""), remote=remote)
            except Exception as e:
                return self.send(400, {"error": str(e)})
            key = src.get("path") or d["source"].strip()
            sid = hashlib.sha1(key.encode()).hexdigest()[:12]
            # Hosts stream forwarding may fetch for this film, and whether this
            # Mac's own user opened it (only then may it point into the home network).
            old = SOURCES.get(sid, {})
            src["hosts"] = set(old.get("hosts", ())) | (
                {urllib.parse.urlparse(src["url"]).netloc.lower()} if "url" in src else set())
            src["opened_locally"] = old.get("opened_locally", False) or not remote
            src["opened_at"] = time.time()
            src["sid"] = sid
            SOURCES[sid] = src
            play = f"/media/{sid}" if "path" in src else f"/proxy/{sid}"
            source = d["source"].strip()
            # The film's names: as sent, else what was saved for it last time.
            names = None if d.get("names") is None else normalize_names(d["names"])
            lib_touch(source, src["title"], src.get("duration"), names)
            resume = lib_load()["pos"].get(source, 0)
            resp = dict(sid=sid, title=src["title"], kind=src["kind"], play_url=play,
                        duration=src.get("duration"), resume=resume, names=film_names(source))
            language = (d.get("language") or "auto").lower()
            if language != "auto" and language not in LANGUAGES:
                return self.send(400, {"error": f"Unknown language code: {language}"})
            if d.get("generate", True):
                job = get_job(src, key, d.get("model") or "medium", language)
                job.source = source
                job.position = float(d["t"]) if d.get("t") is not None else float(resume)
                resp["job"] = job.id
            return self.send(200, resp)
        m = re.match(r"^/api/job/(\w+)/position$", u.path)
        if m and m.group(1) in JOBS:
            job = JOBS[m.group(1)]
            job.position = float(self.body_json().get("t", 0))
            return self.send(200, {"ok": True})
        self.send(404, {"error": "not found"})

    # -- helpers
    def static(self, rel):
        p = os.path.normpath(os.path.join(STATIC, rel))
        if not p.startswith(STATIC) or not os.path.isfile(p):
            return self.send(404, "not found", "text/plain")
        with open(p, "rb") as f:
            self.send(200, f.read(), mimetypes.guess_type(p)[0] or "application/octet-stream")

    def serve_file(self, path):
        AWAKE.touch()
        size = os.path.getsize(path)
        ctype = mimetypes.guess_type(path)[0] or "video/mp4"
        if path.lower().endswith(".mkv"):
            ctype = "video/webm"  # lets Chrome attempt Matroska playback
        start, end = 0, size - 1
        rng = self.headers.get("Range")
        if rng and (m := re.match(r"bytes=(\d*)-(\d*)", rng)):
            if m.group(1):
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else size - 1
            else:
                start = size - int(m.group(2))
            end = min(end, size - 1)
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        if self.command == "HEAD":
            return
        with open(path, "rb") as f:
            f.seek(start)
            left = end - start + 1
            while left > 0:
                buf = f.read(min(1 << 20, left))
                if not buf:
                    break
                self.wfile.write(buf)
                left -= len(buf)

    def proxy(self, src, sid, target):
        """Fetch remote media with the headers the site needs, rewriting HLS playlists."""
        AWAKE.touch()
        target = target or src["url"]
        tp = urllib.parse.urlparse(target)
        # Only the film's own servers (host and port, plus those its playlists point to).
        if tp.scheme not in ("http", "https") or tp.netloc.lower() not in src.get("hosts", ()):
            return self.send(403, {"error": "not part of this film"})
        block_private = not src.get("opened_locally")
        if block_private and private_host(tp.hostname):
            return self.send(403, {"error": "private address refused"})
        hdrs = dict(src["headers"])
        if self.headers.get("Range"):
            hdrs["Range"] = self.headers["Range"]
        tries = 8 if src.get("like_chrome") else 3  # for connections cut off while starting
        for attempt in range(8):
            try:
                if src.get("like_chrome"):
                    r = open_like_chrome(src, target, hdrs, self.command, block_private)
                else:
                    req = urllib.request.Request(target, headers=hdrs, method=self.command)
                    req.block_private = block_private
                    r = _opener.open(req, timeout=30)
            except urllib.error.HTTPError as e:
                r = e
            except Exception as e:  # noqa  (nothing answered)
                if isinstance(e, PermissionError):
                    return self.send(403, {"error": str(e)})
                # Cut off while connecting: try again before the browser notices, from
                # now on looking like Chrome (the site may only be letting browsers in).
                if not _CUT_OFF.search(repr(e)) or attempt >= tries - 1:
                    return self.send(502, {"error": f"couldn't reach the film's server: {e}"})
                if not src.get("like_chrome") and can_look_like_chrome():
                    src["like_chrome"], tries = True, 8
                time.sleep(0.3 * (attempt + 1))
                continue
            # YouTube refuses a brand-new stream link for its first few seconds.
            if r.status == 403 and time.time() - src.get("opened_at", 0) <= 30 and attempt < 4:
                r.close()
                time.sleep(1.5)
                continue
            break
        try:
            return self.forward(r, src, sid, target)
        finally:
            r.close()

    def forward(self, r, src, sid, target):
        ctype = r.headers.get("Content-Type", "")
        is_playlist = "mpegurl" in ctype.lower() or urllib.parse.urlparse(target).path.endswith(".m3u8")
        if is_playlist and self.command == "GET":
            text = r.read().decode("utf-8", errors="replace")
            base = r.geturl() if hasattr(r, "geturl") else target

            def wrap(ref):
                full = urllib.parse.urljoin(base, ref)
                src["hosts"].add(urllib.parse.urlparse(full).netloc.lower())  # the playlist vouches for it
                return f"/proxy/{sid}?u=" + urllib.parse.quote(full, safe="")
            lines = []
            for line in text.splitlines():
                if line and not line.startswith("#"):
                    line = wrap(line.strip())
                elif 'URI="' in line:
                    line = re.sub(r'URI="([^"]+)"', lambda m: f'URI="{wrap(m.group(1))}"', line)
                lines.append(line)
            return self.send(r.status, "\n".join(lines) + "\n", "application/vnd.apple.mpegurl")
        self.send_response(r.status)
        for k in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
            if r.headers.get(k):
                self.send_header(k, r.headers[k])
        # Some servers (YouTube) don't say the size up front. Pass it on in chunks so
        # the browser knows where it ends (otherwise it waits for a timeout).
        chunked = not r.headers.get("Content-Length") and self.command != "HEAD"
        if chunked:
            self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        if self.command == "HEAD":
            return
        while True:
            buf = r.read(1 << 16)
            if not buf:
                break
            self.wfile.write(b"%x\r\n%s\r\n" % (len(buf), buf) if chunked else buf)
        if chunked:
            self.wfile.write(b"0\r\n\r\n")


def main():
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    srv.daemon_threads = True
    threading.Thread(target=AWAKE.watch, daemon=True).start()
    print(f"MuMoNi Player running at http://127.0.0.1:{PORT}", flush=True)
    if LAN:
        ip = lan_address()
        print("\nNetwork mode is ON: other devices on your Wi-Fi can use the player.", flush=True)
        if ip:
            print(f"  On the TV or phone, open:  http://{ip}:{PORT}", flush=True)
        if MDNS:
            print(f"  (or http://{MDNS}:{PORT} on devices that support .local names)", flush=True)
        print(f"  Access code:               {lan_state()['code']}", flush=True)
        print(f"  Files they can open:       {', '.join(pretty_dirs())}\n", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        AWAKE.stop()


if __name__ == "__main__":
    main()
