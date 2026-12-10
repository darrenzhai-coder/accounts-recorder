# -*- coding: utf-8 -*-
"""Wait until the local server answers, then open the default browser.

Called by start.bat (which is ASCII-only on purpose: a UTF-8 batch file with
non-ASCII text is mis-parsed by cmd.exe on a GBK console).

Usage: python tools/open_browser.py 8021
Exits quietly on any failure - it must never block or break the launcher.
"""
from __future__ import annotations

import sys
import time
import urllib.error
import urllib.request
import webbrowser

URL_TEMPLATE = "http://127.0.0.1:{port}/api/health"
PAGE_TEMPLATE = "http://127.0.0.1:{port}/"
TIMEOUT_SECONDS = 40.0
POLL_SECONDS = 0.4


def main(argv: list[str]) -> int:
    port = argv[1] if len(argv) > 1 else "8021"
    health = URL_TEMPLATE.format(port=port)
    page = PAGE_TEMPLATE.format(port=port)
    deadline = time.time() + TIMEOUT_SECONDS
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(health, timeout=2) as response:
                if response.status == 200:
                    try:
                        webbrowser.open(page)
                    except Exception:
                        pass
                    return 0
        except (urllib.error.URLError, OSError, ValueError):
            time.sleep(POLL_SECONDS)
        except Exception:
            time.sleep(POLL_SECONDS)
    # Server never came up: stay silent, the server console shows the real error.
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
