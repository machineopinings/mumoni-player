"""Network-mode safeguards, function by function (test_http.py checks them end to end)."""
import json
import os
import stat

import pytest

import server
from conftest import MEDIA_DIR


# ------------------------------------------------------------------ addresses other devices may not use

@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1", "10.0.0.1", "172.16.5.5", "192.168.1.1",
                                  "169.254.169.254", "0.0.0.0", "224.0.0.1", "fd00::1", "fe80::1",
                                  "no-such-host.invalid", ""])
def test_home_network_and_this_computer_are_private(host):
    assert server.private_host(host)


@pytest.mark.parametrize("host", ["8.8.8.8", "1.1.1.1", "2606:4700:4700::1111"])
def test_internet_addresses_are_not(host):
    assert not server.private_host(host)


# ------------------------------------------------------------------ files other devices may open

@pytest.fixture
def media(tmp_path):
    films = os.path.join(MEDIA_DIR, "sub")
    os.makedirs(films, exist_ok=True)
    for name in ("film.mp4", "LOUD.MKV", "notes.txt", ".hidden.mp4"):
        open(os.path.join(films, name), "w").close()
    outside = tmp_path / "outside.mp4"
    outside.write_text("x")
    links = {"sneaky.mp4": str(outside), "alias.mp4": os.path.join(films, "film.mp4")}
    for name, target in links.items():
        p = os.path.join(MEDIA_DIR, name)
        if os.path.lexists(p):
            os.remove(p)
        os.symlink(target, p)
    sibling = MEDIA_DIR + "-other"  # same prefix, different folder
    os.makedirs(sibling, exist_ok=True)
    open(os.path.join(sibling, "film.mp4"), "w").close()
    return {"films": films, "outside": str(outside), "sibling": sibling}


def test_videos_in_the_media_folder_are_allowed(media):
    assert server.allowed_file(os.path.join(media["films"], "film.mp4"))
    assert server.allowed_file(os.path.join(media["films"], "LOUD.MKV"))
    assert server.allowed_file(os.path.join(MEDIA_DIR, "alias.mp4"))  # link to a film inside


@pytest.mark.parametrize("path", [
    "{films}/notes.txt",                 # not a video
    "{media}/sneaky.mp4",                # link pointing outside
    "{media}/sub/../../outside.mp4",     # climbing out
    "{sibling}/film.mp4",                # folder that only starts with the same name
    "{outside}",
    "/etc/hosts",
])
def test_everything_else_is_refused(media, path):
    p = path.format(films=media["films"], media=MEDIA_DIR, sibling=media["sibling"], outside=media["outside"])
    assert not server.allowed_file(p)


def test_refusal_does_not_reveal_whether_a_file_exists(media):
    errors = []
    for p in (media["outside"], "/no/such/film.mp4"):
        with pytest.raises(ValueError) as e:
            server.resolve(p, remote=True)
        errors.append(str(e.value))
    assert errors[0] == errors[1]


@pytest.mark.parametrize("url", ["http://127.0.0.1:8765/api/info", "http://192.168.1.1/", "http://[::1]/",
                                 "https://169.254.169.254/latest/meta-data/"])
def test_other_devices_cannot_open_home_addresses(url):
    with pytest.raises(ValueError, match="home network"):
        server.resolve(url, remote=True)


def test_media_list_skips_hidden_and_non_video_files(media):
    names = {f["name"] for f in server.list_media_files()}  # other tests may add films too
    assert {"LOUD.MKV", "alias.mp4", "film.mp4"} <= names
    assert not names & {"notes.txt", ".hidden.mp4", "sneaky.mp4"}


# ------------------------------------------------------------------ access code

@pytest.fixture
def lan_file(tmp_path, monkeypatch):
    path = str(tmp_path / "lan.json")
    monkeypatch.setattr(server, "LAN_FILE", path)
    monkeypatch.delenv("MUMONI_CODE", raising=False)
    return path


def test_code_is_six_digits_private_and_stable(lan_file):
    code = server.lan_state()["code"]
    assert len(code) == 6 and code.isdigit()
    assert stat.S_IMODE(os.stat(lan_file).st_mode) == 0o600  # only you can read it
    assert server.lan_state()["code"] == code


def test_chosen_code(lan_file, monkeypatch):
    server.add_session()
    monkeypatch.setenv("MUMONI_CODE", "424242")
    d = server.lan_state()
    assert d["code"] == "424242" and d["sessions"] == []  # a new code signs everyone out


def test_chosen_code_must_be_six_digits(lan_file, monkeypatch):
    monkeypatch.setenv("MUMONI_CODE", "1234")
    with pytest.raises(SystemExit):
        server.lan_state()


def test_signed_in_devices_are_capped(lan_file):
    tokens = [server.add_session() for _ in range(55)]
    with open(lan_file) as f:
        assert json.load(f)["sessions"] == tokens[-50:]


# ------------------------------------------------------------------ shared library

def test_library_keeps_the_latest_30(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "LIBRARY", str(tmp_path / "library.json"))
    for n in range(35):
        server.lib_touch(f"film{n}.mp4", f"Film {n}", 60)
    server.lib_touch("film20.mp4", "Film 20", None)  # opened again: back to the top, length kept
    recent = server.lib_load()["recent"]
    assert len(recent) == 30
    assert recent[0] == {"source": "film20.mp4", "title": "Film 20", "duration": 60}
    assert recent[1]["source"] == "film34.mp4"
