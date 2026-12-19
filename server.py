#!/usr/bin/env python3
"""MuMoNi Player (Multilingual Movie Night): a local video player that overlays
English subtitles on films in any of Whisper's ~100 languages, detected line by
line or chosen in the page.

Subtitles are generated on the fly with Whisper (Russian speech -> English text),
chunk by chunk, starting from wherever you are watching. Runs only on 127.0.0.1.
"""
import hashlib
import json
import mimetypes
import os
import re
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
CACHE = os.path.join(ROOT, "cache")
os.makedirs(CACHE, exist_ok=True)

HOST, PORT = "127.0.0.1", int(os.environ.get("PORT", "8765"))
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


def resolve(source):
    """Turn a user-provided path / URL / web page into something playable."""
    source = source.strip().strip('"').strip("'")
    if source.startswith("file://"):
        source = urllib.parse.unquote(source[7:])
    expanded = os.path.expanduser(source)
    if os.path.isfile(expanded):
        path = os.path.abspath(expanded)
        return dict(path=path, title=os.path.basename(path), headers={}, kind="file",
                    duration=probe_duration(path, {}))

    if not re.match(r"^https?://", source):
        raise ValueError("Not a file on this computer or an http(s) URL")

    low = urllib.parse.urlparse(source).path.lower()
    if low.endswith(MEDIA_EXT):
        headers = {"User-Agent": UA}
        kind = "hls" if low.endswith(".m3u8") else "file"
        return dict(url=source, title=os.path.basename(low), headers=headers, kind=kind,
                    duration=probe_duration(source, headers, kind))

    # A web page: let yt-dlp find the actual stream.
    import yt_dlp
    opts = {"quiet": True, "no_warnings": True, "noplaylist": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(source, download=False)
    if info.get("_type") == "playlist" and info.get("entries"):
        info = next(iter(info["entries"]))
    f = pick_format(info)
    if not f:
        raise ValueError("Couldn't find a playable stream on that page")
    url = f["url"]
    kind = "hls" if "m3u8" in (f.get("protocol") or "") or ".m3u8" in url else "file"
    headers = dict(f.get("http_headers") or info.get("http_headers") or {})
    headers.setdefault("User-Agent", UA)
    dur = info.get("duration") or probe_duration(url, headers, kind)
    return dict(url=url, title=info.get("title") or source, headers=headers, kind=kind, duration=dur)


def pick_format(info):
    """Best single stream with both picture and sound, preferring a plain mp4
    (seeks well) over HLS. Sites often leave codecs unknown, so only rule out
    formats that are explicitly video-only or audio-only."""
    fmts = info.get("formats") or ([info] if info.get("url") else [])
    both = [f for f in fmts if f.get("url") and f.get("vcodec") != "none" and f.get("acodec") != "none"
            and not (f.get("protocol") or "").startswith(("http_dash", "f4m", "ism", "rtmp"))
            and "dash" not in (f.get("format_note") or "").lower()]
    progressive = [f for f in both if (f.get("protocol") or "https").startswith("http")
                   and "m3u8" not in (f.get("protocol") or "") and f.get("ext") in ("mp4", "webm", "m4v", None)]
    hls = [f for f in both if "m3u8" in (f.get("protocol") or "")]
    for group in (progressive, hls, both):
        if group:
            return group[-1]  # yt-dlp lists formats worst -> best
    return None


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
    return src["path"] if "path" in src else src["url"]


def extract_audio(src, start, length):
    cmd = ["ffmpeg", "-nostdin", "-v", "error"]
    if "url" in src:
        cmd += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5",
                *header_args(src["headers"])]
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


# ---------------------------------------------------------------- subtitle jobs

JOBS = {}
_jobs_lock = threading.Lock()


class Job:
    def __init__(self, jid, src, model, language="auto"):
        self.id, self.src, self.model, self.language = jid, src, model, language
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


def get_job(src, source_key, model, language):
    # Russian keeps the key it had before languages were selectable, so subtitles
    # made back then are still found.
    lang_key = "" if language == "ru" else f"|{language}"
    jid = hashlib.sha1(f"{source_key}|{model}|v{SUBS_VERSION}{lang_key}".encode()).hexdigest()[:16]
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
        return json.loads(self.rfile.read(n) or b"{}")

    # -- routes
    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        try:
            if u.path in ("/", "/index.html"):
                return self.static("index.html")
            if u.path.startswith("/static/"):
                return self.static(u.path[len("/static/"):])
            m = re.match(r"^/api/job/(\w+)(?:/subs\.(srt|vtt))?$", u.path)
            if m:
                job = JOBS.get(m.group(1))
                if not job:
                    return self.send(404, {"error": "no such job"})
                if m.group(2):
                    segs = job.status()["segments"]
                    body = to_srt(segs) if m.group(2) == "srt" else to_vtt(segs)
                    return self.send(200, body, "text/plain; charset=utf-8", {
                        "Content-Disposition": f'attachment; filename="subtitles_en.{m.group(2)}"'})
                return self.send(200, job.status())
            m = re.match(r"^/media/(\w+)$", u.path)
            if m and m.group(1) in SOURCES:
                return self.serve_file(SOURCES[m.group(1)]["path"])
            m = re.match(r"^/proxy/(\w+)$", u.path)
            if m and m.group(1) in SOURCES:
                return self.proxy(SOURCES[m.group(1)], m.group(1), q.get("u", [None])[0])
            self.send(404, {"error": "not found"})
        except (BrokenPipeError, ConnectionResetError):
            pass

    do_HEAD = do_GET

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        try:
            if u.path == "/api/open":
                d = self.body_json()
                try:
                    src = resolve(d.get("source", ""))
                except Exception as e:
                    return self.send(400, {"error": str(e)})
                key = src.get("path") or d["source"].strip()
                sid = hashlib.sha1(key.encode()).hexdigest()[:12]
                SOURCES[sid] = src
                play = f"/media/{sid}" if "path" in src else f"/proxy/{sid}"
                resp = dict(sid=sid, title=src["title"], kind=src["kind"], play_url=play,
                            duration=src.get("duration"))
                language = (d.get("language") or "auto").lower()
                if language != "auto" and language not in LANGUAGES:
                    return self.send(400, {"error": f"Unknown language code: {language}"})
                if d.get("generate", True):
                    job = get_job(src, key, d.get("model") or "medium", language)
                    job.position = float(d.get("t") or 0)
                    resp["job"] = job.id
                return self.send(200, resp)
            m = re.match(r"^/api/job/(\w+)/position$", u.path)
            if m and m.group(1) in JOBS:
                job = JOBS[m.group(1)]
                job.position = float(self.body_json().get("t", 0))
                return self.send(200, {"ok": True})
            self.send(404, {"error": "not found"})
        except (BrokenPipeError, ConnectionResetError):
            pass

    # -- helpers
    def static(self, rel):
        p = os.path.normpath(os.path.join(STATIC, rel))
        if not p.startswith(STATIC) or not os.path.isfile(p):
            return self.send(404, "not found", "text/plain")
        with open(p, "rb") as f:
            self.send(200, f.read(), mimetypes.guess_type(p)[0] or "application/octet-stream")

    def serve_file(self, path):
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
        target = target or src["url"]
        hdrs = dict(src["headers"])
        if self.headers.get("Range"):
            hdrs["Range"] = self.headers["Range"]
        req = urllib.request.Request(target, headers=hdrs, method=self.command)
        try:
            r = urllib.request.urlopen(req, timeout=30)
        except urllib.error.HTTPError as e:
            r = e
        ctype = r.headers.get("Content-Type", "")
        is_playlist = "mpegurl" in ctype.lower() or urllib.parse.urlparse(target).path.endswith(".m3u8")
        if is_playlist and self.command == "GET":
            text = r.read().decode("utf-8", errors="replace")
            base = r.geturl() if hasattr(r, "geturl") else target
            wrap = lambda ref: f"/proxy/{sid}?u=" + urllib.parse.quote(urllib.parse.urljoin(base, ref), safe="")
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
        self.end_headers()
        if self.command == "HEAD":
            return
        while True:
            buf = r.read(1 << 16)
            if not buf:
                break
            self.wfile.write(buf)


def main():
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    srv.daemon_threads = True
    print(f"MuMoNi Player running at http://{HOST}:{PORT}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
