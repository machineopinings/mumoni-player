"""Sites that cut off connections (seen with Rutube over a VPN: anything that doesn't
look like a browser is dropped, and the odd browser-like one too). Page lookups
retry looking like Chrome; stream forwarding and the sound for subtitles then go
the same way, retrying cut-offs. A local stand-in site drops the first connections."""
import functools
import gzip
import http.server
import os
import re
import subprocess
import threading
import urllib.request

import pytest

import server


class Site(http.server.SimpleHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    drops = 0           # connections to cut off before answering
    agents = []
    connections = set()

    def log_message(self, *a):
        pass

    def do_GET(self):
        Site.agents.append(self.headers.get("User-Agent", ""))
        Site.connections.add(self.client_address)
        if Site.drops > 0:
            Site.drops -= 1
            self.close_connection = True
            self.connection.close()  # no answer at all, like the cut-offs seen
            return
        m = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
        if m and self.path == "/film.mp4":  # ranges, as video servers do
            data = open(os.path.join(self.directory, "film.mp4"), "rb").read()
            a, b = int(m.group(1)), min(int(m.group(2) or len(data) - 1), len(data) - 1)
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {a}-{b}/{len(data)}")
            self.send_header("Content-Length", str(b - a + 1))
            self.end_headers()
            self.wfile.write(data[a:b + 1])
            return
        if self.path == "/packed.txt":  # compressed on the way, as some servers do
            body = gzip.compress(b"hello " * 2000)
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        return super().do_GET()


@pytest.fixture(scope="module")
def site(make_video, tmp_path_factory):
    root = tmp_path_factory.mktemp("site")
    film = make_video(str(root / "film.mp4"), seconds=4)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", film, "-c", "copy", "-hls_time", "1",
                    "-hls_list_size", "0", "-f", "hls", str(root / "index.m3u8")], check=True)
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Site, directory=str(root)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", root
    srv.shutdown()


@pytest.fixture
def player(site, monkeypatch):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(server, "PORT", srv.server_address[1])
    base, root = site
    Site.drops, Site.agents[:] = 0, []
    Site.connections.clear()

    def film(like_chrome=True, kind="hls", path="/index.m3u8"):
        sid = "chrome" if like_chrome else "plain"
        src = dict(url=base + path, headers={"User-Agent": "not-a-browser"}, kind=kind, like_chrome=like_chrome,
                   hosts={base.split("//")[1]}, opened_locally=True, opened_at=0, sid=sid)
        monkeypatch.setitem(server.SOURCES, sid, src)
        return src

    def get(path, headers=None):
        req = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}{path}", headers=headers or {})
        r = urllib.request.urlopen(req, timeout=30)
        return r.status, r.read()
    yield film, get, base, root
    srv.shutdown()


def test_lookup_retries_like_chrome_after_cut_offs(monkeypatch):
    import yt_dlp
    seen = []

    class FakeYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def extract_info(self, url, download):
            seen.append("impersonate" in self.opts)
            if len(seen) < 4:
                raise yt_dlp.utils.DownloadError("Unable to download video JSON: [SSL: UNEXPECTED_EOF_WHILE_READING]")
            return {"title": "Film"}
    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYDL)
    info, like_chrome = server.page_info("https://example.com/video/1")
    assert info["title"] == "Film" and like_chrome
    assert seen == [False, True, True, True]  # plain first; after a cut-off, like Chrome


def test_lookup_gives_up_at_once_on_other_errors(monkeypatch):
    import yt_dlp
    calls = []

    class FakeYDL:
        def __init__(self, opts):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def extract_info(self, url, download):
            calls.append(1)
            raise yt_dlp.utils.DownloadError("This video is not available")
    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYDL)
    with pytest.raises(yt_dlp.utils.DownloadError):
        server.page_info("https://example.com/video/1")
    assert calls == [1]


def test_forwarding_looks_like_chrome_and_retries_cut_offs(player):
    film, get, base, root = player
    film()
    Site.drops = 4
    status, data = get("/proxy/chrome?u=" + urllib.parse.quote(base + "/film.mp4", safe=""))
    assert status == 200 and data == (root / "film.mp4").read_bytes()
    assert "Chrome" in Site.agents[-1] and "not-a-browser" not in Site.agents


def test_pieces_come_over_one_kept_open_connection(player):
    # Where Chrome-style connections are needed, it's opening new ones that gets cut off.
    film, get, base, root = player
    film()
    pieces = ["index0.ts", "film.mp4", "index0.ts", "index.m3u8", "film.mp4"]
    for name in pieces:
        status, data = get("/proxy/chrome?u=" + urllib.parse.quote(f"{base}/{name}", safe=""))
        assert status == 200 and (name.endswith(".m3u8") or data == (root / name).read_bytes())
    assert len(Site.connections) == 1


def test_open_ended_ranges_are_fetched_a_piece_at_a_time(player, monkeypatch):
    film, get, base, root = player
    film(kind="file", path="/film.mp4")
    monkeypatch.setattr(server, "CHROME_PIECE", 1000)
    status, data = get("/proxy/chrome", {"Range": "bytes=500-"})
    assert status == 206 and data == (root / "film.mp4").read_bytes()[500:1500]


def test_playlists_are_rewritten_on_the_chrome_path_too(player):
    film, get, *_ = player
    film()
    status, data = get("/proxy/chrome")
    assert status == 200 and "/proxy/chrome?u=" in data.decode()


def test_compressed_answers_arrive_whole(player):
    film, get, base, _ = player
    film(kind="file", path="/packed.txt")
    status, data = get("/proxy/chrome")
    assert status == 200 and data == b"hello " * 2000


def test_a_cut_off_switches_a_film_to_chrome_style(player):
    # The lookup may get through plainly by luck while the video servers keep
    # cutting off: the first cut-off switches the film over for good.
    film, get, base, root = player
    src = film(like_chrome=False)
    Site.drops = 2
    status, data = get("/proxy/plain?u=" + urllib.parse.quote(base + "/film.mp4", safe=""))
    assert status == 200 and data == (root / "film.mp4").read_bytes()
    assert src["like_chrome"] and "Chrome" in Site.agents[-1]
    assert server.ffmpeg_input(src).startswith("http://127.0.0.1:")  # the sound follows


def test_giving_up_says_so(player):
    film, get, base, _ = player
    film(like_chrome=False)
    Site.drops = 10
    with pytest.raises(urllib.error.HTTPError) as e:
        get("/proxy/plain?u=" + urllib.parse.quote(base + "/film.mp4", safe=""))
    assert e.value.code == 502 and b"couldn't reach" in e.value.read()


def test_sound_for_subtitles_comes_through_the_player(player):
    film, *_ = player
    src = film()
    assert server.ffmpeg_input(src).startswith("http://127.0.0.1:")
    Site.drops = 3
    audio, err = server.extract_audio(src, 1, 2)
    assert abs(audio.size - 2 * server.SR) < server.SR // 10, err
    assert not [a for a in Site.agents if "Lavf" in a]  # ffmpeg never reached the site itself
