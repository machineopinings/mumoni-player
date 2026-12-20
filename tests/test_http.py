"""End to end: a real player in network mode, visited by "this computer" (127.0.0.1)
and by "another device" (this computer's network address, which the player treats
like a TV on the Wi-Fi). Needs ffmpeg for the test videos; no speech model is used.
"""
import functools
import http.client
import http.server
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import pytest

import server
from conftest import MEDIA_DIR, ROOT, TMP, needs_ffmpeg

pytestmark = needs_ffmpeg
CODE = "135790"


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


class Client:
    """One device. Keeps its sign-in cookie, never follows redirects."""
    opener = urllib.request.build_opener(_NoRedirect)

    def __init__(self, base):
        self.base, self.cookie = base, None

    def __call__(self, path, body=None, headers=None):
        h = dict(headers or {})
        if self.cookie:
            h["Cookie"] = self.cookie
        data = body if isinstance(body, bytes) else (json.dumps(body).encode() if body is not None else None)
        if data is not None:
            h.setdefault("Content-Type", "application/json")
        try:
            resp = self.opener.open(urllib.request.Request(self.base + path, data=data, headers=h), timeout=60)
        except urllib.error.HTTPError as e:
            resp = e
        raw = resp.read()
        try:
            js = json.loads(raw)
        except ValueError:
            js = None
        return resp.status, js, resp.headers, raw


def start_player(port, lan, cache):
    env = dict(os.environ, PORT=str(port), MUMONI_CACHE=cache, MUMONI_MEDIA=MEDIA_DIR, MUMONI_CODE=CODE)
    proc = subprocess.Popen([sys.executable, os.path.join(ROOT, "server.py")] + (["--lan"] if lan else []),
                            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            return proc
        except OSError:
            time.sleep(0.1)
    proc.kill()
    raise RuntimeError("player did not start")


@pytest.fixture(scope="module")
def setup(make_video):
    # Videos: one in the media folder, one outside it, and an HLS stream on a local web server.
    film = make_video(os.path.join(MEDIA_DIR, "http", "Film.mp4"))
    outside = make_video(os.path.join(TMP, "elsewhere", "Private.mp4"))
    hls_dir = os.path.join(TMP, "hls")
    os.makedirs(hls_dir, exist_ok=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", film, "-c", "copy", "-hls_time", "1",
                    "-hls_list_size", "0", "-f", "hls", os.path.join(hls_dir, "index.m3u8")], check=True)
    class Streams(http.server.SimpleHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        refused = {"n": 0}

        def do_GET(self):
            if self.path == "/refuse-first.mp4":  # like YouTube: a brand-new link is refused at first
                Streams.refused["n"] += 1
                if Streams.refused["n"] <= 2:
                    self.send_error(403)
                    return
                body = b"z" * 1000
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path != "/chunked.mp4":
                return super().do_GET()
            # Like YouTube: no size up front, sent in chunks on a kept-open connection.
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for part in (b"x" * 70000, b"y" * 5000):
                self.wfile.write(b"%x\r\n%s\r\n" % (len(part), part))
            self.wfile.write(b"0\r\n\r\n")
    streams = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Streams, directory=hls_dir))
    threading.Thread(target=streams.serve_forever, daemon=True).start()

    port = free_port()
    proc = start_player(port, True, os.path.join(TMP, "http-cache"))
    ip = server.lan_address()
    yield dict(film=film, outside=outside, port=port, ip=ip,
               hls=f"http://127.0.0.1:{streams.server_address[1]}/index.m3u8",
               mac=Client(f"http://127.0.0.1:{port}"),
               tv=Client(f"http://{ip}:{port}") if ip else None)
    proc.terminate()
    proc.wait(10)
    streams.shutdown()


@pytest.fixture(scope="module")
def tv(setup):
    if not setup["tv"]:
        pytest.skip("this computer has no network address to act as another device")
    return setup["tv"]


@pytest.fixture(scope="module")
def signed_in_tv(setup, tv):
    other = Client(tv.base)
    status, _, headers, _ = other("/api/login", {"code": CODE})
    assert status == 200
    other.cookie = headers["Set-Cookie"].split(";")[0]
    return other


# ------------------------------------------------------------------ before signing in

def test_other_devices_see_the_sign_in_page_first(tv):
    status, _, headers, _ = tv("/")
    assert status == 302 and headers["Location"] == "/login"
    status, _, _, page = tv("/login")
    assert status == 200 and b"access code" in page.lower()


@pytest.mark.parametrize("path", ["/api/library", "/api/info", "/media/x", "/proxy/x"])
def test_everything_else_needs_the_code(tv, path):
    assert tv(path)[0] == 401


def test_nothing_can_be_opened_without_the_code(tv):
    assert tv("/api/open", {"source": "/etc/hosts"})[0] == 401


def test_code_typed_into_the_address_bar_goes_back_to_sign_in(tv):
    status, _, headers, _ = tv("/login135790")
    assert status == 302 and headers["Location"] == "/login?typed=1"


# ------------------------------------------------------------------ this computer

def test_this_computer_needs_no_code_and_sees_it(setup):
    status, info, _, _ = setup["mac"]("/api/info")
    assert status == 200 and info["lan"] and info["is_local"] and info["code"] == CODE


def test_other_names_for_the_player_are_refused(setup):
    # A web page can't reach the player through a look-alike domain (DNS rebinding).
    assert setup["mac"]("/", headers={"Host": f"evil.example:{setup['port']}"})[0] == 403


def test_requests_from_other_websites_are_refused(setup):
    status, *_ = setup["mac"]("/api/open", {"source": setup["film"]}, headers={"Origin": "https://evil.example"})
    assert status == 403


# ------------------------------------------------------------------ signing in

def test_wrong_code_is_refused(setup):
    # From this computer, so the lockout test below starts from a clean count.
    status, body, _, _ = setup["mac"]("/api/login", {"code": "000000"})
    assert status == 403 and "Wrong" in body["error"]


def test_right_code_signs_in_with_a_safe_cookie(setup, tv):
    status, _, headers, _ = Client(tv.base)("/api/login", {"code": CODE})
    cookie = headers["Set-Cookie"]
    assert status == 200 and cookie.startswith("mumoni=")
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie


def test_signed_in_devices_do_not_see_the_code(signed_in_tv):
    status, info, _, _ = signed_in_tv("/api/info")
    assert status == 200 and not info["is_local"] and info["code"] is None


def test_forged_cookie_is_refused(tv):
    forged = Client(tv.base)
    forged.cookie = "mumoni=forged"
    assert forged("/api/info")[0] == 401


# ------------------------------------------------------------------ files

def test_other_devices_list_and_play_films_in_the_media_folder(setup, signed_in_tv):
    names = [f["name"] for f in signed_in_tv("/api/library")[1]["files"]]
    assert "Film.mp4" in names
    status, body, _, _ = signed_in_tv("/api/open", {"source": setup["film"], "generate": False})
    assert status == 200
    status, _, headers, data = signed_in_tv(body["play_url"], headers={"Range": "bytes=0-99"})
    assert status == 206 and len(data) == 100


@pytest.mark.parametrize("path", ["/etc/hosts", "~/.ssh/id_rsa", "{media}/../elsewhere/Private.mp4",
                                  "file:///etc/hosts"])
def test_other_devices_cannot_open_files_elsewhere(signed_in_tv, path):
    status, body, _, _ = signed_in_tv("/api/open", {"source": path.format(media=MEDIA_DIR), "generate": False})
    assert status == 400 and "Other devices can only open" in body["error"]


def test_films_this_computer_opened_elsewhere_stay_on_it(setup, signed_in_tv):
    status, body, _, _ = setup["mac"]("/api/open", {"source": setup["outside"], "generate": False})
    assert status == 200
    assert signed_in_tv(body["play_url"], headers={"Range": "bytes=0-99"})[0] == 403
    locked = [x for x in signed_in_tv("/api/library")[1]["recent"] if x.get("locked")]
    assert locked == [{"source": "", "title": "Private.mp4", "duration": locked[0]["duration"],
                       "pos": 0, "locked": True}]  # listed, but not where it is


# ------------------------------------------------------------------ addresses and stream forwarding

@pytest.mark.parametrize("url", ["http://127.0.0.1:{port}/api/info", "http://localhost:{port}/",
                                 "http://192.168.1.1/", "http://169.254.169.254/latest/"])
def test_other_devices_cannot_make_this_computer_fetch_home_addresses(setup, signed_in_tv, url):
    status, body, _, _ = signed_in_tv("/api/open", {"source": url.format(port=setup["port"]), "generate": False})
    assert status == 400 and "home network" in body["error"]


def test_streams_this_computer_opened_play_on_other_devices(setup, signed_in_tv):
    status, body, _, _ = setup["mac"]("/api/open", {"source": setup["hls"], "generate": False})
    assert status == 200 and body["kind"] == "hls"
    status, _, _, playlist = signed_in_tv(body["play_url"])
    assert status == 200 and playlist.startswith(b"#EXTM3U")
    segment = next(line for line in playlist.decode().splitlines() if line.startswith("/proxy/"))
    status, _, _, data = signed_in_tv(segment)
    assert status == 200 and len(data) > 1000


def test_forwarding_ends_when_a_size_less_response_ends(setup):
    # YouTube sends pieces without a size. Forwarded as-is, a browser (which keeps the
    # connection open) couldn't tell where a piece ended and waited for a timeout.
    url = setup["hls"].replace("index.m3u8", "chunked.mp4")
    play = setup["mac"]("/api/open", {"source": url, "generate": False})[1]["play_url"]
    conn = http.client.HTTPConnection("127.0.0.1", setup["port"], timeout=5)  # keep-alive, like a browser
    conn.request("GET", play)
    resp = conn.getresponse()
    assert resp.status == 200 and resp.read() == b"x" * 70000 + b"y" * 5000  # times out if it can't tell
    conn.request("GET", play)  # and the connection is still usable
    assert len(conn.getresponse().read()) == 75000
    conn.close()


def test_a_new_link_refused_at_first_is_retried(setup):
    url = setup["hls"].replace("index.m3u8", "refuse-first.mp4")
    play = setup["mac"]("/api/open", {"source": url, "generate": False})[1]["play_url"]
    status, _, _, data = setup["mac"](play)
    assert status == 200 and data == b"z" * 1000


@pytest.mark.parametrize("target", ["https://example.com/", "http://127.0.0.1:{port}/api/info",
                                    "file:///etc/hosts", "http://127.0.0.1:{stream}@evil.example/"])
def test_forwarding_only_reaches_the_films_own_server(setup, signed_in_tv, target):
    sid = setup["mac"]("/api/open", {"source": setup["hls"], "generate": False})[1]["sid"]
    stream_port = urllib.parse.urlparse(setup["hls"]).port
    u = urllib.parse.quote(target.format(port=setup["port"], stream=stream_port), safe="")
    assert signed_in_tv(f"/proxy/{sid}?u={u}")[0] == 403


# ------------------------------------------------------------------ shared library

def test_position_saved_on_one_device_resumes_on_another(setup, signed_in_tv):
    signed_in_tv("/api/position", {"source": setup["film"], "t": 2.7})
    recent = setup["mac"]("/api/library")[1]["recent"]
    assert [x["pos"] for x in recent if x["source"] == setup["film"]] == [2]
    assert setup["mac"]("/api/open", {"source": setup["film"], "generate": False})[1]["resume"] == 2


def test_names_are_saved_with_the_film(setup, signed_in_tv):
    body = setup["mac"]("/api/open", {"source": setup["film"], "generate": False,
                                      "names": " Charlie  Brown,Snoopy "})[1]
    assert body["names"] == "Charlie Brown, Snoopy"
    # Opened again on another device without sending names: the saved ones come back.
    assert signed_in_tv("/api/open", {"source": setup["film"], "generate": False})[1]["names"] == "Charlie Brown, Snoopy"
    # Changed from the names box.
    assert signed_in_tv("/api/names", {"source": setup["film"], "names": "Pig-Pen"})[1]["names"] == "Pig-Pen"
    entry = next(x for x in setup["mac"]("/api/library")[1]["recent"] if x["source"] == setup["film"])
    assert entry["names"] == "Pig-Pen"
    # Cleared on purpose: stays cleared.
    assert setup["mac"]("/api/open", {"source": setup["film"], "generate": False, "names": ""})[1]["names"] == ""


def test_only_this_computer_can_import_into_the_library(signed_in_tv):
    assert signed_in_tv("/api/library/import", {"recent": [{"source": "/etc/passwd"}]})[0] == 403


def test_oversized_requests_are_refused(signed_in_tv):
    assert signed_in_tv("/api/position", b"x" * 300_000)[0] == 400


# ------------------------------------------------------------------ last: it locks this address out for a while

def test_five_wrong_codes_then_a_wait(tv):
    guesser = Client(tv.base)
    statuses = [guesser("/api/login", {"code": "000000"})[0] for _ in range(6)]
    assert statuses == [403] * 5 + [429]
    status, body, _, _ = guesser("/api/login", {"code": CODE})
    assert status == 429 and "Try again" in body["error"]  # even the right code waits


# ------------------------------------------------------------------ without --lan

def test_normal_mode_refuses_other_devices(setup):
    if not setup["ip"]:
        pytest.skip("this computer has no network address to act as another device")
    port = free_port()
    proc = start_player(port, False, os.path.join(TMP, "normal-cache"))
    try:
        with pytest.raises(OSError):
            socket.create_connection((setup["ip"], port), timeout=2).close()
        assert Client(f"http://127.0.0.1:{port}")("/api/info")[1]["lan"] is False
    finally:
        proc.terminate()
        proc.wait(10)
