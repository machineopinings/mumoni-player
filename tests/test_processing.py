"""The fiddly parts of turning speech into subtitles, tested without a speech model."""
import hashlib
import json
import re
import threading
from types import SimpleNamespace as NS

import numpy as np
import pytest

import server


# ------------------------------------------------------------------ picking a stream

def fmt(**kw):
    return dict({"url": "https://cdn.example/x", "vcodec": "avc1", "acodec": "mp4a", "protocol": "https", "ext": "mp4"}, **kw)


def test_prefers_plain_mp4_over_hls():
    hls = fmt(protocol="m3u8_native", ext="mp4", url="https://cdn.example/a.m3u8")
    mp4 = fmt(url="https://cdn.example/a.mp4")
    assert server.pick_format({"formats": [mp4, hls]}) is mp4


def test_takes_the_best_of_a_group():
    low, high = fmt(url="https://cdn.example/360.mp4"), fmt(url="https://cdn.example/1080.mp4")
    assert server.pick_format({"formats": [low, high]}) is high  # yt-dlp lists worst -> best


def test_falls_back_to_hls():
    hls = fmt(protocol="m3u8_native")
    assert server.pick_format({"formats": [hls]}) is hls


def test_skips_video_only_audio_only_and_dash():
    formats = [fmt(acodec="none"), fmt(vcodec="none"), fmt(protocol="http_dash_segments"),
               fmt(format_note="DASH video")]
    assert server.pick_format({"formats": formats}) is None


def test_unknown_codecs_are_allowed():
    # ok.ru leaves codecs blank: that broke playback once.
    f = {"url": "https://cdn.example/v", "protocol": "m3u8_native"}
    assert server.pick_format({"formats": [f]}) is f


def youtube_like():
    # Picture and sound only as separate streams; two HLS playlists, one sharper.
    hls = "https://manifest.example/hls_variant/master.m3u8"
    low = "https://manifest.example/low/master.m3u8"
    return {"formats": [
        fmt(vcodec="none", acodec="mp4a", protocol="https", url="https://cdn.example/audio"),
        fmt(vcodec="avc1", acodec="none", protocol="https", url="https://cdn.example/video"),
        fmt(vcodec="none", acodec="mp4a", protocol="m3u8_native", manifest_url=hls, url="https://cdn.example/a.m3u8"),
        fmt(vcodec="avc1", acodec="none", protocol="m3u8_native", manifest_url=hls, height=1080,
            url="https://cdn.example/v.m3u8", http_headers={"User-Agent": "yt"}),
        fmt(vcodec="avc1", acodec="none", protocol="m3u8_native", manifest_url=low, height=360,
            url="https://cdn.example/l.m3u8"),
    ]}


def test_separate_streams_fall_back_to_the_master_playlist():
    info = youtube_like()
    assert server.pick_format(info) is None
    f = server.master_playlist(info)
    assert f["url"] == "https://manifest.example/hls_variant/master.m3u8"
    assert "m3u8" in f["protocol"] and f["http_headers"] == {"User-Agent": "yt"}


def test_a_stream_with_picture_and_sound_still_comes_first():
    info = youtube_like()
    info["formats"].append(fmt(url="https://cdn.example/360.mp4"))
    assert server.pick_format(info)["url"] == "https://cdn.example/360.mp4"


def test_sharper_hls_beats_a_small_plain_file():
    # YouTube with the solver working: a 360p file, and HLS up to 1080p.
    master = "https://manifest.example/master.m3u8"
    info = {"formats": [fmt(url="https://cdn.example/360.mp4", height=360),
                        fmt(protocol="m3u8_native", height=720, manifest_url=master, url="https://cdn.example/720.m3u8"),
                        fmt(protocol="m3u8_native", height=1080, manifest_url=master, url="https://cdn.example/1080.m3u8")]}
    assert server.pick_format(info)["url"] == master


def test_equally_sharp_plain_file_still_wins():
    info = {"formats": [fmt(protocol="m3u8_native", height=720, url="https://cdn.example/720.m3u8"),
                        fmt(url="https://cdn.example/720.mp4", height=720)]}
    assert server.pick_format(info)["url"] == "https://cdn.example/720.mp4"
    info = {"formats": [fmt(protocol="m3u8_native", url="https://cdn.example/x.m3u8"),  # ok.ru: sizes unknown
                        fmt(url="https://cdn.example/x.mp4")]}
    assert server.pick_format(info)["url"] == "https://cdn.example/x.mp4"


def test_no_playlist_no_fallback():
    assert server.master_playlist({"formats": [fmt(acodec="none")]}) is None


def test_single_stream_page():
    info = {"url": "https://cdn.example/only.mp4", "ext": "mp4"}
    assert server.pick_format(info) is info


# ------------------------------------------------------------------ filtering invented lines

def seg(text, no_speech=0.1, logprob=-0.3, start=0.0, end=2.0, words=None):
    return NS(text=text, no_speech_prob=no_speech, avg_logprob=logprob, start=start, end=end, words=words)


@pytest.mark.parametrize("text", ["Thanks for watching!", "  ", "Subscribe to the channel",
                                  "Subtitles by the Amara.org community", "Продолжение следует...",
                                  "The end.", "See you in the next video"])
def test_drops_invented_lines(text):
    assert server.hallucination(seg(text))


@pytest.mark.parametrize("text", ["Where are you going?", "That's the end of it.", "Watch out!"])
def test_keeps_real_lines(text):
    assert not server.hallucination(seg(text))


def test_drops_unsure_line_over_silence():
    assert server.hallucination(seg("Hmm.", no_speech=0.9, logprob=-1.5))


def test_keeps_shouted_line_over_music():
    # Shouting over music scores a high no-speech probability, but the words are clear.
    assert not server.hallucination(seg("Come back!", no_speech=0.9, logprob=-0.5))


# ------------------------------------------------------------------ cutting into cues

def words(text, start=0.0, each=0.3):
    out, t = [], start
    for w in text.split(" "):
        out.append(NS(word=" " + w, start=t, end=t + each))
        t += each
    return out


def test_segment_without_word_times_is_one_cue():
    assert server.split_segment(seg(" Hello. ", start=1, end=2), 60) == [(61, 62, "Hello.")]


def test_long_segment_splits_into_readable_cues():
    text = " ".join(["something"] * 40)
    cues = server.split_segment(seg(text, words=words(text)), 100)
    assert len(cues) > 1
    assert " ".join(c[2] for c in cues) == text          # nothing lost or repeated
    assert all(len(c[2]) <= server.MAX_CHARS for c in cues)
    assert all(c[0] >= 100 for c in cues)                 # offset applied
    assert all(a[1] <= b[0] for a, b in zip(cues, cues[1:]))  # in order, no overlap


def test_splits_at_sentence_ends():
    text = "I arrived last night and the train was very late. Would you like some coffee now?"
    cues = server.split_segment(seg(text, words=words(text)), 0)
    assert [c[2] for c in cues] == ["I arrived last night and the train was very late.",
                                    "Would you like some coffee now?"]


def test_no_tiny_orphan_at_the_end():
    text = "This sentence is long enough to be split into two lines of subtitles, okay?"
    cues = server.split_segment(seg(text + " Yes.", words=words(text + " Yes.")), 0)
    assert cues[-1][2].endswith("Yes.") and len(cues[-1][2]) > 12


# ------------------------------------------------------------------ grouping speech into pieces

def test_long_speech_is_cut_at_the_quietest_moment(monkeypatch):
    monkeypatch.setattr(server, "speech_regions", lambda audio: [[0.0, 40.0]])
    rng = np.random.default_rng(0)
    audio = (rng.standard_normal(40 * server.SR) * 0.3).astype(np.float32)
    audio[int(17.0 * server.SR):int(17.6 * server.SR)] = 0  # a pause
    clips = server.speech_clips(audio)
    assert 17.0 <= clips[0][1] <= 17.6
    assert all(b - a <= 25.0 for a, b in clips)
    assert clips[0][0] == 0.0 and clips[-1][1] == 40.0
    assert all(a[1] == b[0] for a, b in zip(clips, clips[1:]))  # no gaps


def test_nearby_speech_is_grouped(monkeypatch):
    monkeypatch.setattr(server, "speech_regions", lambda audio: [[0, 3], [3.5, 6], [8, 9], [9.1, 9.2]])
    clips = server.speech_clips(np.zeros(10 * server.SR, dtype=np.float32))
    assert clips == [(0, 6), (8, 9.2)]


def test_tiny_blips_are_dropped(monkeypatch):
    monkeypatch.setattr(server, "speech_regions", lambda audio: [[0, 0.2], [5, 8]])
    assert server.speech_clips(np.zeros(10 * server.SR, dtype=np.float32)) == [(5, 8)]


# ------------------------------------------------------------------ assembling a film's subtitles

def bare_job(tmp_path, total=5):
    job = server.Job.__new__(server.Job)  # no background thread, no model
    job.id, job.language, job.heard = "test", "auto", {}
    job.done, job.segments, job.position, job.total = set(), [], 0.0, total
    job.lock = threading.Lock()
    job.cache = str(tmp_path / "test.json")
    return job


def test_merge_keeps_lines_centred_in_the_chunk(tmp_path):
    job = bare_job(tmp_path)
    job.merge(1, [(70, 72, "inside"), (54, 57, "belongs to chunk 0"), (121, 123, "belongs to chunk 2")])
    assert [s[2] for s in job.segments] == ["inside"]
    saved = json.loads((tmp_path / "test.json").read_text())
    assert saved["done"] == [1] and saved["segments"] == [[70, 72, "inside"]]


def test_merge_fills_the_edge_next_to_a_finished_chunk(tmp_path):
    job = bare_job(tmp_path)
    job.merge(0, [(10, 12, "early")])
    job.merge(1, [(57, 59, "edge line chunk 0 missed")])
    assert [s[2] for s in job.segments] == ["early", "edge line chunk 0 missed"]


def test_merge_skips_duplicates_and_caps_length(tmp_path):
    job = bare_job(tmp_path)
    job.merge(0, [(10, 12, "hello")])
    job.merge(0, [(10.2, 12.1, "hello again"), (20, 40, "very long")])
    assert job.segments == [[10, 12, "hello"], [20, 27, "very long"]]


def test_next_chunk_starts_where_you_watch_then_wraps(tmp_path):
    job = bare_job(tmp_path, total=5)
    job.position, job.done = 130, {2}
    assert job.next_chunk() == 3
    job.done = {2, 3, 4}
    assert job.next_chunk() == 0
    job.done = {0, 1, 2, 3, 4}
    assert job.next_chunk() is None


def test_next_chunk_for_live_streams(tmp_path):
    job = bare_job(tmp_path, total=None)
    job.position, job.done = 65, {1, 2}
    assert job.next_chunk() == 3


# ------------------------------------------------------------------ cache names and subtitle files

def test_russian_cache_name_is_unchanged():
    # Subtitles made before languages were selectable must still be found.
    expected = hashlib.sha1(f"film.mp4|medium|v{server.SUBS_VERSION}".encode()).hexdigest()[:16]
    assert server.job_id("film.mp4", "medium", "ru") == expected


def test_cache_names_differ_by_language_and_model():
    names = {server.job_id("film.mp4", m, lang) for m in ("small", "medium") for lang in ("ru", "fr", "auto")}
    assert len(names) == 6


def test_srt_and_vtt():
    segs = [[1.5, 3.25, "Hello."], [3661.0, 3662.5, "Later."]]
    assert server.to_srt(segs) == ("1\n00:00:01,500 --> 00:00:03,250\nHello.\n\n"
                                   "2\n01:01:01,000 --> 01:01:02,500\nLater.\n")
    assert server.to_vtt(segs).startswith("WEBVTT\n\n00:00:01.500 --> 00:00:03.250\nHello.\n")


# ------------------------------------------------------------------ names

NAMES = "Charlie Brown, Snoopy, Lucy, Pig-Pen, Peppermint Patty, Marcie"


def test_names_are_tidied():
    assert server.normalize_names("  Charlie  Brown,Snoopy ;\n Pig-Pen,, ") == "Charlie Brown, Snoopy, Pig-Pen"
    assert server.normalize_names(None) == ""


def test_long_name_lists_are_cut_at_a_whole_name():
    names = server.normalize_names(", ".join(f"Name{n:03d}" for n in range(100)))
    assert len(names) <= server.NAMES_MAX and re.fullmatch(r"(Name\d{3}, )*Name\d{3}", names)


def test_sound_shape_matches_misheard_names():
    assert server.sound_shape("Big Ben") == server.sound_shape("Pig-Pen")
    assert server.sound_shape("Peppermint Petty") == server.sound_shape("Peppermint Patty")
    assert server.sound_shape("Marcy") == server.sound_shape("Marcie")
    assert server.sound_shape("Snoopy") != server.sound_shape("Sally")


@pytest.mark.parametrize("before, after", [
    ("You look cool, Big Ben.", "You look cool, Pig-Pen."),
    ("Big Ben.", "Pig-Pen."),
    ("This is Peppermint Petty. How are you?", "This is Peppermint Patty. How are you?"),
    ("I'll think about it, Marcy.", "I'll think about it, Marcie."),
    ("That's Marcy's book.", "That's Marcie's book."),
    ("Big-Ben is here", "Pig-Pen is here"),
])
def test_misheard_names_are_fixed(before, after):
    assert server.fix_names(before, NAMES) == after


@pytest.mark.parametrize("text", [
    "What a lousy day.",            # lower case: not a name
    "Charlie Brown, come out!",     # already right
    "Gekyl-Berefin",                # other names keep their spelling and hyphen
    "Hello, Chuck.",
    "Snow? Snow!",
])
def test_everything_else_is_left_alone(text):
    assert server.fix_names(text, NAMES) == text


@pytest.mark.parametrize("before, after", [
    ("Are we going tonight, Fedia?", "Are we going tonight, Fedya?"),
    ("Luci, wait!", "Lucy, wait!"),
    ("Fed's here.", "Fed's here."),        # sounds alike, spelled too differently
    ("Fido, come.", "Fido, come."),
    ("Lacey said so.", "Lacey said so."),
    ("Thank you, Lucy.", "Thank you, Lucy."),
])
def test_short_names_need_a_close_spelling_too(before, after):
    assert server.fix_names(before, "Fedya, Lucy") == after


def test_no_names_no_changes():
    assert server.fix_names("You look cool, Big Ben.", "") == "You look cool, Big Ben."


def test_suggests_names_heard_in_the_subtitles():
    segs = [[0, 1, t] for t in [
        "Charlie Brown, come out!", "Where is Charlie Brown?", "You look cool, Big Ben.", "Big Ben.",
        "Hello, Linus.", "Thank you, Linus.", "Snow? Snow!", "I like snow.", "Oh, hello.", "Monday, then. See you Monday.",
        "Go, Franklin!"]]
    got = [n for n, _ in server.suggest_names(segs)]
    assert got[:3] == ["Big Ben", "Charlie Brown", "Linus"]  # most heard first (ties alphabetical)
    assert "Snow" not in got        # also written in lower case: a word, not a name
    assert "Monday" not in got and "Oh" not in got
    assert "Franklin" not in got    # heard only once


def test_suggestions_leave_out_names_already_listed():
    segs = [[0, 1, t] for t in ["You look cool, Big Ben.", "Big Ben.", "Hi, Linus.", "Bye, Linus."]]
    assert [n for n, _ in server.suggest_names(segs, "Pig-Pen")] == ["Linus"]  # Big Ben sounds like Pig-Pen
