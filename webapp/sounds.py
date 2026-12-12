"""Music for still pictures: your own files in the sounds folder, played in a random order for as long as you transmit.

Each file is decoded by its own ffmpeg to raw 48 kHz stereo and its loudness is evened out (so a quiet file and a loud one do not
jump); the transmitting ffmpeg reads the result from its standard input at real-time speed and converts it to the audio format of
the symbol rate. When a file ends the next one starts at once; the same file never plays twice in a row.
"""
import os
import random
import subprocess
from pathlib import Path

import paths

SOUNDS = Path(os.environ.get("DATV_SOUNDS", paths.DATA / "sounds"))
EXTS = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".opus", ".flac"}
LOUDNESS = "loudnorm=I=-18:TP=-2:LRA=11,aresample=48000"
SILENCE_S = 1                      # when nothing can be played: this much silence per round, so the encoder never starves
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def list_sounds(folder=None):
    folder = Path(folder) if folder else SOUNDS
    folder.mkdir(parents=True, exist_ok=True)
    return sorted(p.name for p in folder.iterdir() if p.suffix.lower() in EXTS and p.is_file())


class Shuffle:
    """Random order without repeats: every file once, then a new random order whose first file is not the one just played."""

    def __init__(self, names, rng=None):
        self.names, self.rng, self.bag, self.last = list(names), rng or random.Random(), [], None

    def next(self):
        if not self.names:
            return None
        if not self.bag:
            self.bag = self.names[:]
            self.rng.shuffle(self.bag)
            if len(self.bag) > 1 and self.bag[-1] == self.last:        # pop() takes the end: never the same file twice in a row
                self.bag[0], self.bag[-1] = self.bag[-1], self.bag[0]
        self.last = self.bag.pop()
        return self.last


def decoder_command(ffmpeg, path):
    return [str(ffmpeg), "-nostdin", "-hide_banner", "-loglevel", "error", "-i", str(path), "-vn", "-af", LOUDNESS,
            "-ar", "48000", "-ac", "2", "-f", "s16le", "-"]


def feeder(folder, ffmpeg, names=None):
    """feed(stdin, stop_event): writes the music as raw s16le 48 kHz stereo to the encoder until stop_event is set."""
    folder = Path(folder) if folder else SOUNDS
    order = Shuffle(names if names is not None else list_sounds(folder))

    def feed(stdin, stop):
        failures = 0
        while not stop.is_set():
            name = order.next()
            played = 0
            if name:
                proc = subprocess.Popen(decoder_command(ffmpeg, folder / name), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                        stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
                try:
                    while not stop.is_set():
                        chunk = proc.stdout.read(65536)
                        if not chunk:
                            break
                        played += len(chunk)
                        stdin.write(chunk)
                except (BrokenPipeError, OSError, ValueError):
                    return
                finally:
                    if proc.poll() is None:
                        proc.kill()
                    proc.wait()
            if played:
                failures = 0
                continue
            failures += 1                                              # a file that cannot be decoded is skipped
            if failures > len(order.names):                            # none of them works: silence, never a stalled stream
                try:
                    stdin.write(bytes(48000 * 4 * SILENCE_S))
                except (BrokenPipeError, OSError, ValueError):
                    return

    return feed
