"""Launch a Playwright browser, installing its build first if this Playwright's is missing.

The browser cache (~/.cache/ms-playwright) is per machine, and every canopy update that
bumps Playwright makes it stale: the runtime then wants a build number the box never
downloaded, and the launch dies with "Executable doesn't exist at …/chromium_headless_shell-
<build>/…" before the first page, which is every fresh fleet box's first render.
Installing the missing build once (~130 MB, ~1 min; a no-op re-check is <1 s) and relaunching fixes it;
any other launch failure (a missing system library, a bad flag) is re-raised untouched.
"""
from __future__ import annotations

import subprocess
import sys

MISSING_BROWSER = "Executable doesn't exist"


def install_browser(name: str = "chromium", *, tag: str = "canopy") -> bool:
    """Download the `name` build this Playwright expects. True when the install succeeded."""
    print(f"{tag}: {name} is missing for this Playwright; installing it (one time)…", file=sys.stderr)
    try:
        done = subprocess.run([sys.executable, "-m", "playwright", "install", name],
                              capture_output=True, text=True, timeout=600)
    except (subprocess.TimeoutExpired, OSError) as exc:
        print(f"{tag}: install failed: {exc}", file=sys.stderr)
        return False
    if done.returncode != 0:
        print(f"{tag}: install failed: {(done.stderr or done.stdout)[-400:]}", file=sys.stderr)
    return done.returncode == 0


def launch(browser_type, *, tag: str = "canopy", **kwargs):
    """`browser_type.launch(**kwargs)` (sync API), installing the build once if it is missing."""
    try:
        return browser_type.launch(**kwargs)
    except Exception as exc:  # noqa: BLE001 — anything but a missing build is re-raised below
        if MISSING_BROWSER not in str(exc) or not install_browser(browser_type.name, tag=tag):
            raise
    return browser_type.launch(**kwargs)
