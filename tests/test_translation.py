"""Subtitles in other languages: translated from the English lines in the background,
nearest the viewer first, kept in cache/, and redone only for lines a name fix
changes. A stand-in translator marks each line instead of loading the real model."""
import http.server
import json
import threading
import time
import urllib.request

import pytest

import server


def fake_translate(calls):
    def translate(lines, lang):
        calls.append(list(lines))
        return [f"[{lang}] {t}" for t in lines]
    return translate


@pytest.fixture
def player(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "LIBRARY", str(tmp_path / "library.json"))
    monkeypatch.setattr(server, "CACHE", str(tmp_path))
    calls = []
    monkeypatch.setattr(server, "translate_lines", fake_translate(calls))
    monkeypatch.setattr(server, "_mt", object())  # "model loaded"
    job = server.Job.__new__(server.Job)  # no background thread, no speech model
    job.id, job.language, job.heard, job.total, job.running_chunk = "trjob", "ru", {}, 1, None
    job.state, job.error, job.done, job.position = "done", None, {0}, 0.0
    job.segments = [[t, t + 1, f"Line {t}."] for t in range(0, 40, 2)] + [[50, 51, "Hello, Big Ben."]]
    job.lock = threading.Lock()
    job.source = "film.mp4"
    monkeypatch.setitem(server.JOBS, job.id, job)
    server.lib_touch("film.mp4", "Film", 60)
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def call(path, body=None):
        req = urllib.request.Request(base + path, json.dumps(body).encode() if body is not None else None,
                                     {"Content-Type": "application/json"})
        raw = urllib.request.urlopen(req, timeout=10).read()
        return raw.decode() if "/subs." in path else json.loads(raw)
    yield call, job, calls, tmp_path
    srv.shutdown()
    server.TRANSLATIONS.clear()


def wait_until_translated(call, path):
    for _ in range(100):
        d = call(path)
        if not d["translating"]:
            return d
        time.sleep(0.05)
    raise AssertionError("translation didn't finish")


def test_english_needs_no_translation(player):
    call, _, calls, _ = player
    for path in ("/api/job/trjob", "/api/job/trjob?subs=en", "/api/job/trjob?subs=klingon"):
        d = call(path)
        assert d["subs"] == "en" and d["translating"] == 0 and d["segments"][0][2] == "Line 0."
    assert calls == []


def test_lines_are_translated_in_the_background_nearest_first(player):
    call, job, calls, tmp_path = player
    job.position = 30.0
    first = call("/api/job/trjob?subs=es")
    assert first["subs"] == "es" and first["translating"] == 21  # nothing ready yet, nothing blocks
    d = wait_until_translated(call, "/api/job/trjob?subs=es")
    assert len(d["segments"]) == 21 and d["segments"][0] == [0, 1, "[es] Line 0."]
    assert calls[0][0] == "Line 30."  # where the viewer is, first
    assert json.loads((tmp_path / "trjob.es.json").read_text())["Line 2."] == "[es] Line 2."
    assert job.segments[0][2] == "Line 0."  # the English subtitles are untouched


def test_saved_translations_are_reused(player):
    call, _, calls, tmp_path = player
    (tmp_path / "trjob.fr.json").write_text(json.dumps({f"Line {t}.": f"Ligne {t}." for t in range(0, 40, 2)}))
    d = wait_until_translated(call, "/api/job/trjob?subs=fr")
    assert d["segments"][1][2] == "Ligne 2."
    assert calls == [["Hello, Big Ben."]]  # only the line not saved before


def test_a_name_fix_retranslates_only_the_lines_it_changed(player):
    call, _, calls, _ = player
    wait_until_translated(call, "/api/job/trjob?subs=de")
    calls.clear()
    call("/api/names", {"source": "film.mp4", "names": "Pig-Pen"})
    d = wait_until_translated(call, "/api/job/trjob?subs=de")
    assert d["segments"][-1][2] == "[de] Hello, Pig-Pen."
    assert calls == [["Hello, Pig-Pen."]]


def test_download_waits_for_every_line(player):
    call, *_ = player
    srt = call("/api/job/trjob/subs.srt?subs=it")
    texts = [block.split("\n")[2] for block in srt.strip().split("\n\n")]
    assert len(texts) == 21 and all(t.startswith("[it] ") for t in texts)
    assert texts[-1] == "[it] Hello, Big Ben."


def test_languages_are_offered_to_the_page(player):
    call, *_ = player
    langs = dict(call("/api/info")["sub_langs"])
    assert langs["es"] == "Spanish" and "en" not in langs
