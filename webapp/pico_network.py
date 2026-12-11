"""Find PicoTuners on the network: each one announces itself by UDP on port 9997. Nothing is sent.

One background listener, started at the first question; only that first question waits for announcements.
"""

import socket
import threading
import time

PORT = 9997
LISTEN_S = 2.5
_seen = {}                # serial -> {serial, address, port}
_started = None


def parse(text, sender):
    """The tuner an announcement describes, or None if it is not one we can use."""
    if "picotuner broadcast" not in text.lower():
        return None
    values = {}
    for line in text.splitlines():
        for key in ("Pico Serial", "IP Address", "Mode", "Base IP Port"):
            if line.strip().lower().startswith(key.lower() + " "):
                values[key] = line.strip()[len(key):].strip()
    port = values.get("Base IP Port", "")
    if (not values.get("Pico Serial") or values.get("IP Address") != sender
            or values.get("Mode", "").lower() != "winterhill" or not port.isdigit() or not 1 <= int(port) <= 65490):
        return None
    return dict(serial=values["Pico Serial"], address=sender, port=int(port))


def _listen(sock):
    while True:
        try:
            data, sender = sock.recvfrom(2048)
        except OSError:
            time.sleep(1)
            continue
        tuner = parse(data.decode("ascii", errors="replace"), sender[0])
        if tuner:
            _seen[tuner["serial"]] = tuner


def found():
    """[{serial, address, port}, ...] of the network PicoTuners heard so far."""
    global _started
    if _started is None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("", PORT))
        except OSError:
            sock.close()
            return []
        threading.Thread(target=_listen, args=(sock,), daemon=True).start()
        _started = time.monotonic()
    time.sleep(max(0.0, _started + LISTEN_S - time.monotonic()))
    return [_seen[serial] for serial in sorted(_seen)]
