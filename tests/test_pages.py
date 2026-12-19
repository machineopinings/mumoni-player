"""Runs check_pages.js (older-TV-browser syntax check) when Node.js and acorn are installed."""
import os
import shutil
import subprocess

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))


@pytest.mark.skipif(not shutil.which("node"), reason="Node.js is not installed")
def test_pages_work_in_older_tv_browsers():
    if not os.path.isdir(os.path.join(HERE, "node_modules", "acorn")):
        pytest.skip("run: npm install --prefix tests acorn@8")
    result = subprocess.run(["node", os.path.join(HERE, "check_pages.js")], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
