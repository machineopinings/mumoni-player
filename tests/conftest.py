"""Shared test setup.

The server reads its settings when it is imported, so point it at throwaway
folders first: tests never touch your real subtitle cache, library or access code.
No speech model is loaded by any test.
"""
import os
import shutil
import subprocess
import sys
import tempfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix="mumoni-tests-")
CACHE_DIR = os.path.join(TMP, "cache")
MEDIA_DIR = os.path.realpath(os.path.join(TMP, "media"))
os.makedirs(CACHE_DIR)
os.makedirs(MEDIA_DIR)
os.environ["MUMONI_CACHE"] = CACHE_DIR
os.environ["MUMONI_MEDIA"] = MEDIA_DIR
os.environ.pop("MUMONI_CODE", None)
sys.path.insert(0, ROOT)

import server  # noqa: E402,F401  (imported here so it reads the settings above)

HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
needs_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg is not installed")


def pytest_sessionfinish(session, exitstatus):
    shutil.rmtree(TMP, ignore_errors=True)


@pytest.fixture(scope="session")
def make_video():
    """make_video(path, seconds): a small real video (test picture plus a tone)."""
    if not HAVE_FFMPEG:
        pytest.skip("ffmpeg is not installed")

    def make(path, seconds=3):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        subprocess.run(["ffmpeg", "-v", "error", "-y",
                        "-f", "lavfi", "-i", f"testsrc=size=320x180:rate=25:duration={seconds}",
                        "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", path],
                       check=True)
        return path
    return make
