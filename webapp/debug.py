"""Debug lines in the terminal C3CAST runs in. DEBUG is on when run from source and off in the packaged C3CAST.exe;
C3CAST_DEBUG=1 or 0 overrides."""
import os
import time

import paths

DEBUG = os.environ.get("C3CAST_DEBUG", "").strip() != "0" and (not paths.FROZEN or os.environ.get("C3CAST_DEBUG", "").strip() == "1")


def log(area, text):
    """e.g.  18:22:04.120  TUNER   discovery done in 2531 ms"""
    if not DEBUG:
        return
    now = time.time()
    try:
        print(f"{time.strftime('%H:%M:%S', time.localtime(now))}.{int(now % 1 * 1000):03d}  {area:<6}  {text}", flush=True)
    except (OSError, ValueError, UnicodeError):
        pass                                    # a debug line must never stop anything


def ms(since):
    """Milliseconds since a time.perf_counter() value, as text."""
    return f"{(time.perf_counter() - since) * 1000:.0f} ms"
