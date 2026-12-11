"""OBS as a source: one permanent SRT listener (ffmpeg), independent of the transmission (the way QOCAST does it).

OBS streams (Start Streaming, Custom server srt://<this PC>:9001). One ffmpeg receives that stream and
  - copies picture and sound, untouched, to a local UDP relay; the transmit encoder reads the relay, so OBS can keep
    streaming before, during and after a transmission without reconnecting;
  - makes a small live picture (JPEG) for the preview on the page.
Only one program can listen on the SRT port, so the transmit encoder never opens it itself.
"""
import socket
import subprocess
import threading
import time
from collections import deque

PREVIEW_FPS = 10
SILENT_S = 8                    # no packet for this long: the connection is considered lost


class ObsReceiver:
    def __init__(self, port, ffmpeg, latency_us=500_000):
        self.port = port
        self.ffmpeg = str(ffmpeg)
        self.latency_us = latency_us
        self.log = deque(maxlen=10)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._threads = []
        self._proc = None
        self._relay = self._sender = None
        self._target = None
        self._last_packet = None
        self._frame = (0, b"")         # (counter, newest JPEG)
        self.running = False

    # ---- state
    @property
    def connected(self):
        with self._lock:
            last = self._last_packet
        return last is not None and time.monotonic() - last < SILENT_S

    def status(self):
        note = ""
        if not self.running:
            note = ""
        elif not self.connected:
            note = f"Waiting for OBS: in OBS press Start Streaming (server srt://127.0.0.1:{self.port})."
            if self.log:
                note += " " + self.log[-1]
        return dict(listening=self.running, connected=self.connected, note=note)

    def frame(self):
        with self._lock:
            return self._frame

    # ---- the transmit encoder's input
    def allocate_tx_input(self):
        """A loopback port for this transmission and the url the encoder reads; the relay forwards to it from now on."""
        if not self.connected:
            raise RuntimeError("OBS is not connected. Press Start Streaming in OBS first.")
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as reserve:
            reserve.bind(("127.0.0.1", 0))
            port = reserve.getsockname()[1]
        self.forward_to(("127.0.0.1", port))
        return f"udp://127.0.0.1:{port}?fifo_size=32768&overrun_nonfatal=1&buffer_size=1048576&timeout=3000000"

    def forward_to(self, target):
        with self._lock:
            self._target = target

    # ---- life cycle
    def start(self):
        with self._lock:
            if self.running:
                return
            self._stop.clear()
            self._relay = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._relay.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1048576)
            self._relay.bind(("127.0.0.1", 0))
            self._relay.settimeout(0.2)
            self._sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._last_packet = None
            self.running = True
            self._threads = [threading.Thread(target=self._relay_packets, daemon=True, name="obs-relay"),
                             threading.Thread(target=self._supervise, daemon=True, name="obs-listener")]
        for thread in self._threads:
            thread.start()

    def stop(self):
        self._stop.set()
        self.forward_to(None)
        proc = self._proc
        if proc is not None and proc.poll() is None:
            proc.kill()
        for thread in self._threads:
            if thread is not threading.current_thread():
                thread.join(3)
        with self._lock:
            for sock in (self._relay, self._sender):
                if sock:
                    sock.close()
            self._relay = self._sender = None
            self._threads = []
            self._last_packet = None
            self._frame = (0, b"")
            self.running = False

    def _relay_packets(self):
        while not self._stop.is_set():
            try:
                packet, _ = self._relay.recvfrom(65536)
            except socket.timeout:
                continue
            except OSError:
                break
            with self._lock:
                self._last_packet = time.monotonic()
                target = self._target
            if target:
                try:
                    self._sender.sendto(packet, target)
                except OSError:
                    pass                                    # the transmission may have ended just now

    def _command(self):
        source = f"srt://0.0.0.0:{self.port}?mode=listener&latency={self.latency_us}"
        return [self.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "warning",
                "-probesize", "1000000", "-analyzeduration", "1000000", "-i", source,
                "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", "-mpegts_flags", "+resend_headers", "-pat_period", "0.1",
                "-flush_packets", "1", "-f", "mpegts", f"udp://127.0.0.1:{self._relay.getsockname()[1]}?pkt_size=1316",
                "-map", "0:v:0", "-an", "-vf", f"fps={PREVIEW_FPS},scale=640:-2",
                "-c:v", "mjpeg", "-q:v", "6", "-f", "image2pipe", "pipe:1"]

    def _read_frames(self, proc):
        buf = b""
        while True:
            chunk = proc.stdout.read1(65536)
            if not chunk:
                return
            buf += chunk
            while True:                                     # a JPEG runs from FFD8 to FFD9
                start = buf.find(b"\xff\xd8")
                end = buf.find(b"\xff\xd9", start + 2) if start >= 0 else -1
                if start < 0 or end < 0:
                    break
                frame, buf = buf[start:end + 2], buf[end + 2:]
                with self._lock:
                    self._frame = (self._frame[0] + 1, frame)

    def _read_errors(self, proc):
        for raw in iter(proc.stderr.readline, b""):
            line = raw.decode(errors="replace").strip()
            if line and "I/O error" not in line and "End of file" not in line:
                self.log.append(line[:160])

    def _supervise(self):
        while not self._stop.is_set():
            try:
                proc = subprocess.Popen(self._command(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except OSError as exc:
                self.log.append(str(exc))
                self._stop.wait(2)
                continue
            self._proc = proc
            threading.Thread(target=self._read_frames, args=(proc,), daemon=True).start()
            threading.Thread(target=self._read_errors, args=(proc,), daemon=True).start()
            was_connected = False
            while not self._stop.is_set() and proc.poll() is None:
                now = self.connected
                if was_connected and not now:               # OBS went quiet but the listener hangs on: start it again
                    proc.kill()
                    break
                was_connected = was_connected or now
                self._stop.wait(0.3)
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            with self._lock:
                self._last_packet = None                    # OBS stopped: not connected until packets arrive again
                self._frame = (0, b"")
            self.forward_to(None)
            self._stop.wait(1)
