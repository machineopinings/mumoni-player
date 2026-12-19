"""The subtitles sent to the page and the .srt download come with names fixed;
the saved subtitles don't change. Uses a finished stand-in job, no speech model."""
import http.server
import json
import threading
import urllib.request

import pytest

import server


@pytest.fixture
def player(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "LIBRARY", str(tmp_path / "library.json"))
    job = server.Job.__new__(server.Job)  # no background thread, no model
    job.id, job.language, job.heard, job.total, job.running_chunk = "namesjob", "ru", {}, 1, None
    job.state, job.error, job.done = "done", None, {0}
    job.segments = [[1, 2, "You look cool, Big Ben."], [3, 4, "Big Ben."], [5, 6, "Hi, Linus."], [7, 8, "Bye, Linus."]]
    job.lock = threading.Lock()
    job.source = "film.mp4"
    monkeypatch.setitem(server.JOBS, job.id, job)
    server.lib_touch("film.mp4", "Film", 10)
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def call(path, body=None):
        req = urllib.request.Request(base + path, json.dumps(body).encode() if body is not None else None,
                                     {"Content-Type": "application/json"})
        raw = urllib.request.urlopen(req, timeout=10).read()
        return raw.decode() if path.endswith(".srt") else json.loads(raw)
    yield call, job
    srv.shutdown()


def test_names_fix_subtitles_at_once_without_redoing_them(player):
    call, job = player
    first = call("/api/job/namesjob")
    assert first["names"] == "" and first["segments"][0][2] == "You look cool, Big Ben."
    assert [n for n, _ in first["suggested_names"]] == ["Big Ben", "Linus"]

    assert call("/api/names", {"source": "film.mp4", "names": "Pig-Pen, Linus"})["names"] == "Pig-Pen, Linus"
    after = call("/api/job/namesjob")
    assert [s[2] for s in after["segments"][:2]] == ["You look cool, Pig-Pen.", "Pig-Pen."]
    assert after["names"] == "Pig-Pen, Linus" and after["suggested_names"] == []
    assert "You look cool, Pig-Pen." in call("/api/job/namesjob/subs.srt")
    assert job.segments[0][2] == "You look cool, Big Ben."  # saved subtitles untouched
