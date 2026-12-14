"""The USB camera test: can THIS computer encode the live camera in real time at the table size, and does the stream fit the channel?

Nothing goes on air. For one codec / symbol rate / FEC it runs the real transmission encoder for a few seconds on the camera
(output to a file), biggest picture size first, and goes down the size list until one passes. The answer is remembered per
codec, symbol rate and FEC, and the camera source then uses it instead of the table size.
"""
import json
import os
import re
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import paths
import qo100_enc

SIZES = ["1920x1080", "1600x900", "1280x720", "960x540", "854x480", "640x360"]
SECONDS = 10                      # length of each trial
MIN_SPEED = 0.95                  # encoding speed relative to real time: below this the PC cannot keep up
SAME_SPEED = 0.03                 # speeds this close at two sizes: the source, not the computer, sets the speed
MIN_SOURCE_SPEED = 0.50           # ... but a source that delivers less than half of the pictures is not accepted
MIN_FRAMES = 0.90                # share of the expected pictures that must come out
MAX_OVER = 1.03                   # stream size relative to the multiplex rate: above this it overflows the channel
MIN_NULL = 1.0                    # percent of empty packets a passing size must leave in the stream (a safety margin)
SPARE_ABOVE = 4.0                 # more empty packets than this: the video bitrate is raised to use the room
TARGET_NULL = 3.0                 # ... aiming at this share of empty packets
SPARE_STEPS = 3                   # at most this many raises
MAX_BOOST = 1.3                   # and at most this factor over the table video bitrate
OBS_STEP = 0.05                   # OBS: the video bitrate is raised this much per step ...
OBS_MIN_NULL = 5.0                # ... while this share stays empty: an OBS picture can get busier after the test
FILE = paths.DATA / "camera_sizes.json"
_lock = threading.Lock()


def _key(codec, sr_ks, fec, source="camera"):
    """The camera keeps the original key form; other sources (OBS) get their own, since their workload differs."""
    return f"{codec}|{sr_ks}|{fec}" if source == "camera" else f"{source}|{codec}|{sr_ks}|{fec}"


def remembered(codec, sr_ks, fec, source="camera"):
    """The picture size this PC passed in the test for this codec / symbol rate / FEC (and source), or None."""
    try:
        size = json.loads(FILE.read_text()).get(_key(codec, sr_ks, fec, source))
        return qo100_enc.capped_size(sr_ks, fec, size, source)
    except (OSError, ValueError):
        return None


def remembered_boost(codec, sr_ks, fec, source="camera"):
    """The video bitrate factor the test found room for (1 = the table rate)."""
    try:
        value = float(json.loads(FILE.read_text()).get(_key(codec, sr_ks, fec, source) + "|boost", 1.0))
    except (OSError, ValueError, TypeError):
        return 1.0
    return value if 1.0 <= value <= MAX_BOOST else 1.0


def remember(codec, sr_ks, fec, size, source="camera", boost=1.0):
    with _lock:
        try:
            table = json.loads(FILE.read_text())
        except (OSError, ValueError):
            table = {}
        key = _key(codec, sr_ks, fec, source)
        table[key] = size
        if boost > 1.0:
            table[key + "|boost"] = round(boost, 3)
        else:
            table.pop(key + "|boost", None)
        FILE.write_text(json.dumps(table, indent=2))


def forget(codec, sr_ks, fec, source="camera"):
    with _lock:
        try:
            table = json.loads(FILE.read_text())
        except (OSError, ValueError):
            return
        key = _key(codec, sr_ks, fec, source)
        if (table.pop(key, None) is not None) | (table.pop(key + "|boost", None) is not None):
            FILE.write_text(json.dumps(table, indent=2))


def null_share(path):
    """Percent of the transport stream's packets that are empty (null packets, PID 0x1FFF): the room left in the channel."""
    total = nulls = 0
    with open(path, "rb") as f:
        while True:
            chunk = f.read(188 * 2000)
            usable = len(chunk) - len(chunk) % 188
            if not usable:
                break
            for i in range(0, usable, 188):
                total += 1
                if chunk[i] == 0x47 and ((chunk[i + 1] & 0x1F) << 8 | chunk[i + 2]) == 0x1FFF:
                    nulls += 1
    return 100.0 * nulls / total if total else None


def candidates(codec, sr_ks, fec, source="camera"):
    """Sizes to try, biggest first: the table size for this source and every smaller one."""
    top = qo100_enc.table_size(sr_ks, fec, source)
    width = int(top.split("x")[0])
    return [s for s in SIZES if int(s.split("x")[0]) <= width]


def judge(stats, muxrate, fps, stderr, ignore_speed=False):
    """(passed, one plain sentence) from what the trial measured: frames, speed, file bytes, empty packets, ffmpeg's warnings.
    ignore_speed: leave out the picture count and the speed (used to see whether speed was the only thing that failed)."""
    expected = fps * SECONDS
    if stats.get("frames", 0) <= 0 or stats.get("bytes", 0) <= 0:
        return False, "no picture came out of the camera"
    low = stderr.lower()
    if "real-time buffer" in low and ("too full" in low or "dropping" in low):
        return False, "too slow: the computer cannot encode this size live, pictures were lost"
    if not ignore_speed and stats["frames"] < MIN_FRAMES * expected:
        return False, f"too slow: only {stats['frames']} of {expected} pictures were made"
    speed = stats.get("steady")
    if not ignore_speed and speed is not None and speed < MIN_SPEED:
        return False, f"too slow: the computer works at {speed:.2f}x live speed, it needs 1x"
    rate = stats["bytes"] * 8 / stats["seconds"] if stats.get("seconds") else 0
    if rate > MAX_OVER * muxrate:
        return False, f"too big: the stream needs {round(rate / 1000)} kb/s, the channel carries {round(muxrate / 1000)} kb/s"
    if "muxrate" in low or "underflow" in low or "overflow" in low:
        return False, "too big: the stream does not fit in the channel"
    empty = stats.get("null_pct")
    if empty is not None and empty < MIN_NULL:
        return False, f"too tight: only {empty:.1f} % of the channel is left free, at least {MIN_NULL:g} % is wanted as a safety margin"
    room = f" and {empty:.1f} % of the channel stays free" if empty is not None else ""
    return True, f"OK: the computer keeps up{room}"


def next_boost(boost, null_pct, video_bps, muxrate):
    """The video bitrate factor for the next try, to bring the empty packets from null_pct down to TARGET_NULL; capped at MAX_BOOST.
    The spare share of the channel (in bits) is added to the video bitrate."""
    spare = (null_pct - TARGET_NULL) / 100 * muxrate
    return min(MAX_BOOST, round(boost * (1 + spare / (video_bps * boost)), 3))


def steady_speed(samples, fps):
    """Encoding speed relative to real time AFTER the first picture came out. Encoders such as H.266 and AV1 need seconds before the
    first picture (warm-up); averaging over that would fail a computer that keeps up perfectly once running.
    None when the window is too short to say (judge then has no steady value and does not fail on speed)."""
    if len(samples) < 3 or samples[-1][0] - samples[0][0] < 2.5:
        return None
    return (samples[-1][1] - samples[0][1]) / (samples[-1][0] - samples[0][0]) / fps


_PROGRESS = re.compile(r"^(\w+)=\s*(.*)$")


def trial(command_for, size, fps, muxrate, cancel, boost=1.0):
    """Run one trial. command_for(size, boost) is the transmission command (output on stdout), or (command, feed) when the source is
    fed from here (the clock's frames): feed(stdin, stop_event) writes them. Returns (passed, sentence, percent of empty packets or None, what was measured)."""
    made = command_for(size, boost)
    command, feed = made if isinstance(made, tuple) else (made, None)
    command = list(command)
    handle, out = tempfile.mkstemp(suffix=".ts", prefix="c3cast-test-")
    os.close(handle)
    try:
        command = command[:-1] + ["-t", str(SECONDS), "-progress", "pipe:1", "-stats_period", "1", "-y", out]
        proc = subprocess.Popen(command, stdin=subprocess.PIPE if feed else subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                encoding="utf-8", errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        err = []
        done = threading.Event()
        if feed:
            threading.Thread(target=feed, args=(proc.stdin.buffer, done), daemon=True).start()   # raw frames: bytes, not text
        threading.Thread(target=lambda: err.extend(proc.stderr), daemon=True).start()
        watchdog = threading.Timer(SECONDS + 25, proc.kill)         # whatever ffmpeg prints (or not), a trial never hangs
        watchdog.daemon = True
        watchdog.start()
        stats = {}
        samples = []                                  # (wall time, pictures out) at every progress report
        started = time.time()
        for line in proc.stdout:
            m = _PROGRESS.match(line.strip())
            if m:
                if m[1] == "frame" and m[2].isdigit():
                    stats["frames"] = int(m[2])
                elif m[1] == "progress" and stats.get("frames"):
                    samples.append((time.time(), stats["frames"]))
            if cancel.is_set():
                proc.kill()
                break
            if time.time() - started > SECONDS + 25:
                proc.kill()
                return False, "the encoder did not finish in time", None, {}
        done.set()
        proc.wait()
        watchdog.cancel()
        if cancel.is_set():
            return False, "stopped", None, {}
        stats["steady"] = steady_speed(samples, fps)
        stats["bytes"] = Path(out).stat().st_size if Path(out).exists() else 0
        stats["seconds"] = SECONDS
        text = "".join(err)
        if proc.returncode and not stats.get("frames"):
            tail = [l for l in text.splitlines() if l.strip()][-1:] or ["ffmpeg stopped"]
            return False, f"the camera could not be opened ({tail[0][:90]})", None, {}
        stats["null_pct"] = null_share(out) if stats["bytes"] else None
        stats["stderr"] = text
        return (*judge(stats, muxrate, fps, text), stats["null_pct"], stats)
    finally:
        try:
            os.remove(out)
        except OSError:
            pass


class CameraTest:
    """One test at a time, run in a thread; status() is what the page shows."""

    def __init__(self):
        self.lock = threading.Lock()
        self.cancel = threading.Event()
        self.thread = None
        self.state = {"state": "idle", "steps": [], "size": None, "text": ""}

    @property
    def running(self):
        return self.state["state"] == "running"

    def status(self):
        with self.lock:
            return json.loads(json.dumps(self.state))

    def _set(self, **changes):
        with self.lock:
            self.state.update(changes)

    def _step(self, index, **changes):
        with self.lock:
            self.state["steps"][index].update(changes)

    def start(self, codec, sr_ks, fec, command_for, source="camera", alive=None, finish=None):
        """command_for(size) builds the transmission command for the source at that picture size.
        alive(): False when the source went away during a trial (OBS stopped streaming); finish(): called when the test is over."""
        with self.lock:
            if self.state["state"] == "running":
                raise ValueError("the test is already running")
            sizes = candidates(codec, sr_ks, fec, source)
            mux = qo100_enc.settings(sr_ks, fec, codec=codec)["muxrate"]
            self.cancel.clear()
            head = [{"size": "1. Picture size", "state": "head", "note": ""}] if source == "obs" else []
            self.state = {"state": "running", "source": source, "steps": head + [{"size": s, "state": "wait", "note": ""} for s in sizes], "size": None,
                          "text": "", "codec": codec, "sr": sr_ks, "fec": fec,
                          "encoder": qo100_enc.settings(sr_ks, fec, codec=codec)["encoder"]}
        fps = qo100_enc.settings(sr_ks, fec, codec=codec)["fps"]
        self.thread = threading.Thread(target=self._run, args=(codec, sr_ks, fec, sizes, mux, fps, command_for, source, alive, finish), daemon=True)
        self.thread.start()

    def stop(self):
        self.cancel.set()

    def _spare_room(self, video, size, mux, fps, command_for, alive, empty):
        """The size passed with `empty` percent of empty packets. When that is a lot, raise the video bitrate (at most SPARE_STEPS
        times, at most MAX_BOOST) and keep the last raise that still passes. Returns the factor (1.0 = none), or None when stopped."""
        boost = 1.0
        for _ in range(SPARE_STEPS):
            if empty is None or empty <= SPARE_ABOVE or boost >= MAX_BOOST:
                break
            wanted = next_boost(boost, empty, video, mux)
            if wanted <= boost + 0.02:                                  # not worth another 10 s trial
                break
            with self.lock:
                self.state["steps"].append({"size": "Sharper picture:", "state": "run",
                                            "note": f"trying a video rate of {round(video * wanted / 1000)} kb/s instead of {round(video / 1000)} ..."})
                index = len(self.state["steps"]) - 1
            ok, note, found, _ = trial(command_for, size, fps, mux, self.cancel, wanted)
            if self.cancel.is_set():
                self._step(index, state="wait", note="")
                return None
            if not ok and alive is not None and not alive():
                self._step(index, state="fail", note="the source stopped sending")
                return None
            rate = f"video rate {round(video * wanted / 1000)} kb/s instead of {round(video / 1000)}"
            self._step(index, state="ok" if ok else "fail",
                       note=f"{rate} fits" + (f", {found:.1f} % of the channel stays free" if found is not None else "") if ok
                       else f"{rate} does not work ({note}), not used")
            if not ok:
                break
            if found is not None and empty is not None and found > empty - 0.5:     # the encoder did not use the extra rate: stop here
                boost = wanted
                break
            boost, empty = wanted, found
        return boost

    def _add(self, **step):
        with self.lock:
            self.state["steps"].append(step)
            return len(self.state["steps"]) - 1

    def _ramp(self, video, size, mux, fps, command_for, alive, empty):
        """OBS, after the size passed with `empty` percent of empty packets: raise the video bitrate step by step and keep the last
        step that leaves enough room. Returns (factor, why it stopped), or None when stopped or OBS went away."""
        kbps = lambda factor: f"{round(video * factor / 1000)} kb/s"
        self._add(size="2. Sharper picture (raising the video bitrate)", state="head", note="")
        self._add(size=kbps(1), state="ok", note="normal" + (f", {empty:.1f} % of the channel free" if empty is not None else ""))
        boost = 1.0
        if empty is None or empty < OBS_MIN_NULL + 1:
            return boost, "there is no room in the channel to raise it"
        for k in range(1, round((MAX_BOOST - 1) / OBS_STEP) + 1):
            wanted = round(1 + k * OBS_STEP, 2)
            index = self._add(size=kbps(wanted), state="run", note=f"+{k * OBS_STEP:.0%}, trying ...")
            ok, note, found, stats = trial(command_for, size, fps, mux, self.cancel, wanted)
            if self.cancel.is_set():
                self._step(index, state="wait", note="")
                return None
            if not ok and alive is not None and not alive():
                self._step(index, state="fail", note="the source stopped sending")
                return None
            if ok and "dts < pcr" in stats.get("stderr", ""):
                ok, note = False, "the stream does not fit in the channel"
            if ok and (found is None or found < OBS_MIN_NULL):
                ok, note = False, f"only {found or 0:.1f} % free, too tight"
            if ok and found > empty - 0.5:                   # the encoder did not use the extra rate
                self._step(index, state="wait", note=f"+{k * OBS_STEP:.0%}, not used by this picture")
                return boost, "this picture does not need more"
            if not ok:
                self._step(index, state="fail", note=f"+{k * OBS_STEP:.0%}, {note}")
                return boost, "the next step no longer fits"
            self._step(index, state="ok", note=f"+{k * OBS_STEP:.0%}, {found:.1f} % of the channel free")
            boost, empty = wanted, found
        return boost, "this is the highest step"

    def _run(self, codec, sr_ks, fec, sizes, mux, fps, command_for, source, alive, finish):
        try:
            slow = []                                       # (index, speed) of sizes that failed ONLY on speed or picture count
            head = 1 if source == "obs" else 0              # OBS has a heading above its sizes
            for i, size in enumerate(sizes):
                if self.cancel.is_set():
                    break
                self._step(head + i, state="run", note="trying ...")
                ok, note, empty, stats = trial(command_for, size, fps, mux, self.cancel)
                if self.cancel.is_set():
                    self._step(head + i, state="wait", note="")
                    break
                if not ok and alive is not None and not alive():
                    self._step(head + i, state="fail", note="the source stopped sending")
                    self._set(state="failed", text="OBS stopped sending during the test. Press Start Streaming in OBS and try again.")
                    return
                self._step(head + i, state="ok" if ok else "fail", note=note)
                if not ok and source in ("camera", "obs") and stats.get("frames") and judge(stats, mux, fps, stats.get("stderr", ""), ignore_speed=True)[0]:
                    slow.append((i, stats.get("steady") or stats["frames"] / SECONDS / fps))
                    # The same speed at a big and a smaller size: the camera (or OBS) is delivering fewer pictures than asked, not the
                    # computer holding back (a smaller picture is easier for the computer, so its speed would have gone up).
                    if len(slow) >= 2 and abs(slow[-1][1] - slow[-2][1]) <= SAME_SPEED and slow[-1][1] >= MIN_SOURCE_SPEED:
                        first = slow[0][0]
                        delivered = round(slow[-1][1] * fps)
                        for k in range(first, i + 1):
                            self._step(head + k, state="wait", note="")
                        self._step(head + first, state="ok", note=f"OK: the computer keeps up. The {'camera' if source == 'camera' else 'source'} delivers about {delivered} pictures per second")
                        remember(codec, sr_ks, fec, sizes[first], source)
                        self._set(state="done", size=sizes[first],
                                  text=f"This computer can do {sizes[first]}. Your {'camera' if source == 'camera' else 'source'} delivers only about {delivered} pictures per second "
                                       f"instead of {fps}, which is why the test looked slow: the computer is not the limit. It will be used from now on.")
                        return
                if ok:
                    video = qo100_enc.source_settings(source, sr_ks, fec, codec, None, size)["video_bps"]
                    if source == "obs":                                # careful steps with a bigger safety margin (_ramp)
                        raised = self._ramp(video, size, mux, fps, command_for, alive, empty)
                        if raised is None:
                            break
                        boost, why = raised
                        remember(codec, sr_ks, fec, size, source, boost)
                        rate = (f"{round(video * boost / 1000)} kb/s (+{boost - 1:.0%})" if boost > 1.0
                                else f"the normal {round(video / 1000)} kb/s")
                        self._set(state="done", size=size, text=f"Result: {size} at {rate}, because {why}. It will be used from now on.")
                        return
                    # The clock's picture never changes, so what the test sees is what goes on air. A camera picture can get
                    # busier after the test, and a raised video rate would then overflow the channel.
                    boost = self._spare_room(video, size, mux, fps, command_for, alive, empty) if source == "clock" else 1.0
                    if boost is None:                                  # stopped, or the source went away
                        break
                    remember(codec, sr_ks, fec, size, source, boost)
                    more = (f" The video rate is raised from {round(video / 1000)} to {round(video * boost / 1000)} kb/s to use the free room "
                            f"in the channel, for a sharper picture." if boost > 1.0 else "")
                    self._set(state="done", size=size, text=f"This computer can do {size}.{more} It will be used from now on.")
                    return
            if self.cancel.is_set():
                self._set(state="stopped", text="Stopped.")
            else:
                notes = [s["note"] for s in self.state["steps"]]
                if any(n.startswith(("the camera could not", "no picture")) for n in notes):
                    text = "The camera did not give a picture. Is another program using it? Close it and try again."
                else:
                    text = "This computer cannot do it, not even at the smallest size. Choose another codec or a lower symbol rate."
                self._set(state="failed", text=text)
        except Exception as exc:                                   # the page must never be left waiting
            self._set(state="failed", text=f"The test failed: {exc}")
        finally:
            if finish is not None:
                finish()
