"""No test of this package, and no script it starts, sends anything (tests/conftest.py)."""
import subprocess
import urllib.error
import urllib.request

import pytest


def test_a_write_is_held_and_a_read_finds_no_host():
    with pytest.raises(SystemExit) as stop:
        urllib.request.urlopen("https://canopy.invalid/x", b"a")
    assert stop.value.code == 97
    with pytest.raises(urllib.error.URLError, match="offline"):
        urllib.request.urlopen("https://canopy.invalid/x")


def test_a_script_is_held_whatever_env_it_is_given():
    out = subprocess.run(["sh", "-c", "echo $CANOPY_TRIAL"], env={"PATH": "/usr/bin:/bin"}, capture_output=True, text=True)
    assert out.stdout == "offline\n"
