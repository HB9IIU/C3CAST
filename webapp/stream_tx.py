"""Live transmission of the SBB clock or a still picture, encoded the QOCAST way (qo100_enc.py) and sent to
host/tx_dvbs.py --ts -.

The transmitter is started first and is given null packets until its 'OK QPSKT' line appears; only then are ffmpeg
(and, for the clock, the frame writer) started, so the clock does not start late. SIGBREAK/SIGTERM/Ctrl-C stops it.
Its output lines (the transmitter's, plus 'ffmpeg: ...' lines) go to stdout for the web page.
"""
import argparse
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "host"))
sys.path.insert(0, str(HERE))
import clock_card  # noqa: E402
import debug  # noqa: E402
import paths  # noqa: E402
import qo100_enc  # noqa: E402
import sounds  # noqa: E402
import version  # noqa: E402


def say(text):
    print(text, flush=True)


def source_settings(source, sr_ks, fec, codec="h265", picture=None, size=None, boost=1.0):
    """The clock uses QOCAST's tested tuning; pictures and the camera use the table defaults (a small picture keeps its own size)."""
    return qo100_enc.source_settings(source, sr_ks, fec, codec, picture, size, boost)


def build(source, picture, sr_ks, fec, callsign, locator, ahead, start_time, camera="", mic="", delay_ms=0, codec="h265", separate_audio=False, look=None, obs_input="", size=None, sound="melody", zoom=1.0, boost=1.0, exact=False):
    """Return (settings, ffmpeg command) for the source. The clock takes raw frames on stdin; a picture or the
    camera is read by ffmpeg itself."""
    provider = f"{version.APP_NAME} @ {locator}"        # what receivers show as "Provider"
    if source == "camera":
        import camera as cam
        s = source_settings(source, sr_ks, fec, codec, None, size, boost)
        inputs, vf, audio_filter = cam.inputs_and_filter(camera, mic, s["size"], s["fps"], callsign, delay_ms, separate_audio, look, zoom)
        return s, qo100_enc.ffmpeg_command(s, inputs, callsign, provider, video_filter=vf, audio_filter=audio_filter, interactive=True)
    if source == "obs":
        # OBS's picture and sound come from the permanent listener (obs_receiver) through a local relay: decode, scale to the TX size, re-encode
        s = source_settings(source, sr_ks, fec, codec, None, size, boost)
        w, h = s["size"].split("x")
        inputs = ["-probesize", "1000000", "-analyzeduration", "1000000", "-i", obs_input]
        vf = f"fps={s['fps']},scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1"
        return s, qo100_enc.ffmpeg_command(s, inputs, callsign, provider, video_filter=vf, audio_filter="aresample=async=1")
    if source == "clock":
        s = source_settings(source, sr_ks, fec, codec, None, size, boost)
        clock_card.CLOCK_AHEAD_SECONDS = ahead
        inputs = ["-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{clock_card.WIDTH}x{clock_card.HEIGHT}",
                  "-framerate", str(s["fps"]), "-i", "-",
                  "-re", "-f", "lavfi", "-i", f"aevalsrc='{clock_card.tone_expression(start_time)}':s=48000:c=mono"]
        return s, qo100_enc.ffmpeg_command(s, inputs, callsign, provider)
    s = source_settings(source, sr_ks, fec, codec, picture, size)
    if exact and size:                                  # the computer test: this very canvas size, whatever the picture's own size
        s["size"], s["still"] = size, "fit"
    w, h = s["size"].split("x")
    audio = {"random": ["-re", "-f", "s16le", "-ar", "48000", "-ac", "2", "-i", "-"],              # music files, fed through stdin
             "none": ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono"]}.get(
        sound, ["-re", "-f", "lavfi", "-i", f"aevalsrc='{qo100_enc.melody_expression()}':s=48000:c=mono"])
    inputs = ["-re", "-loop", "1", "-framerate", str(s["fps"]), "-i", str(picture), *audio]
    vf = (f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1" if s.get("still") == "pad"        # smaller than the table size: not enlarged, bars only
          else f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1")
    return s, qo100_enc.ffmpeg_command(s, inputs, callsign, provider, video_filter=vf)


def zoom_listener(ffmpeg):
    """The web page changes the zoom while on air: it writes 'zoom 2.5' lines to this program's standard input; they go on to ffmpeg."""
    import camera as cam
    try:
        for raw in iter(sys.stdin.buffer.readline, b""):
            parts = raw.decode(errors="replace").split()
            if len(parts) == 2 and parts[0] == "zoom":
                try:
                    zoom = float(parts[1])
                except ValueError:
                    continue
                if cam.ZOOM_MIN <= zoom <= cam.ZOOM_MAX and ffmpeg.poll() is None:
                    ffmpeg.stdin.write(cam.zoom_commands(zoom))
                    ffmpeg.stdin.flush()
    except (OSError, ValueError, AttributeError):
        pass


def pump(stream, prefix, ready=None):
    for raw in iter(stream.readline, b""):
        line = raw.decode(errors="replace").rstrip()
        if not line:
            continue
        say(prefix + line)
        if ready is not None and line.startswith("OK QPSKT"):
            ready.set()


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--codec", choices=tuple(qo100_enc.CODECS), default="h265")
    ap.add_argument("--source", choices=("clock", "picture", "camera", "obs"), required=True)
    ap.add_argument("--picture", default="")
    ap.add_argument("--sound", choices=("melody", "random", "none"), default="melody", help="picture: the test melody, random music from the sounds folder, or silence")
    ap.add_argument("--sounds", default="", help="picture: the folder with the music files (default: the sounds folder)")
    ap.add_argument("--camera", default="")
    ap.add_argument("--mic", default="")
    ap.add_argument("--no-marquee", action="store_true", help="camera: no scrolling text and band at the bottom of the picture")
    ap.add_argument("--no-banner", action="store_true", help="camera: no top band with callsign and clock")
    ap.add_argument("--local-time", action="store_true", help="camera: the clock shows local time instead of UTC")
    ap.add_argument("--size", default="", help="picture, camera, obs or clock: picture size this PC passed in the computer test (default: the table size)")
    ap.add_argument("--boost", type=float, default=1.0, help="camera, obs or clock: video bitrate factor the computer test found room for (default 1)")
    ap.add_argument("--obs-input", default="", help="obs: the local relay the OBS picture comes from")
    ap.add_argument("--separate-audio", action="store_true", help="camera: the sound is from another device than the camera's own microphone")
    ap.add_argument("--zoom", type=float, default=1.0, help="camera: digital zoom at the start (it can be changed live: 'zoom 2.5' on this program's standard input)")
    ap.add_argument("--delay", type=int, default=0, help="camera: audio delay in ms (negative: picture delay)")
    ap.add_argument("--port", required=True)
    ap.add_argument("--freq", required=True)
    ap.add_argument("--baud", type=int, required=True)
    ap.add_argument("--fec", required=True)
    ap.add_argument("--amp", type=int, required=True)
    ap.add_argument("--seconds", type=int, required=True)
    ap.add_argument("--callsign", required=True)
    ap.add_argument("--locator", required=True)
    ap.add_argument("--ahead", type=float, default=5.0)
    a = ap.parse_args(argv)
    if not 1 <= a.amp <= 480:
        ap.error("output level must be 1 to 480; zero disables transmission")
    sr_ks = a.baud // 1000

    stop = threading.Event()

    def on_signal(signum, frame):
        stop.set()

    for name in ("SIGBREAK", "SIGTERM", "SIGINT"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), on_signal)

    if not qo100_enc.ffmpeg_path(a.codec).is_file():
        say(f"ERR ffmpeg not found: {qo100_enc.ffmpeg_path(a.codec)}")
        return 1
    if a.codec == "h266":
        try:
            qo100_enc.require_vvc()
        except ValueError as exc:
            say(f"ERR {exc}")
            return 1
    if a.source == "picture" and not Path(a.picture).is_file():
        say(f"ERR picture not found: {a.picture}")
        return 1
    if a.source == "camera" and not a.camera:
        say("ERR no camera given")
        return 1
    if a.sound == "random" and not sounds.list_sounds(a.sounds or None):
        a.sound = "melody"                                  # no music files: the test melody, as before
    s = source_settings(a.source, sr_ks, a.fec, a.codec, a.picture if a.source == "picture" else None, a.size or None, a.boost)
    runner = subprocess.Popen(
        [*paths.worker_cmd("runner"), "--port", a.port, "--freq", a.freq, "--baud", str(a.baud),
         "--dvbs2", "--mod", "qpsk", "--fec", a.fec, "--ts", "-", "--amp", str(a.amp), "--seconds", str(a.seconds),
         "--pa-enable"],                    # arms the PTT output (GPIO10 / D10): high while RF is on, low otherwise
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    ready = threading.Event()
    threading.Thread(target=pump, args=(runner.stdout, "", ready), daemon=True).start()
    ffmpeg = None
    status = 0
    try:
        say(f"{a.source}: {qo100_enc.CODECS[a.codec]}{' experimental' if a.codec in ('h266', 'av1') else ''} ({'GPU' if s['encoder'].endswith('_nvenc') else 'software'}) {s['size']} at {s['fps']} fps, video {s['video_bps'] // 1000} kb/s + audio {s['audio_k']} kb/s, "
            f"mux {s['muxrate'] // 1000} kb/s" + (f", {a.callsign} {a.locator}, lead {a.ahead:g} s" if a.source == "clock" else ""))
        deadline = time.time() + 40
        while not ready.is_set() and not stop.is_set() and runner.poll() is None and time.time() < deadline:
            time.sleep(0.05)
        if not ready.is_set():
            if not stop.is_set():
                say("ERR transmitter did not start" if runner.poll() is None else f"ERR transmitter exited with code {runner.returncode}")
                status = 1
        else:
            start_time = time.time() + 0.5
            s, command = build(a.source, a.picture, sr_ks, a.fec, a.callsign, a.locator, a.ahead, start_time, a.camera, a.mic, a.delay, a.codec, a.separate_audio,
                               {"marquee": not a.no_marquee, "banner": not a.no_banner, "local_time": a.local_time}, a.obs_input, a.size or None, a.sound, a.zoom, a.boost)
            if a.codec == "h266":
                say("H.266: encoder warming up; the transmitter sends null packets until video arrives. Real-time performance is experimental.")
            if debug.DEBUG:
                say("ffmpeg command: " + subprocess.list2cmdline(command))
            ffmpeg = subprocess.Popen(command, stdin=subprocess.PIPE if a.source in ("clock", "camera") or (a.source == "picture" and a.sound == "random") else subprocess.DEVNULL,
                                      stdout=runner.stdin, stderr=subprocess.PIPE)
            runner.stdin.close()        # ffmpeg holds the pipe now; the transmitter sees EOF if ffmpeg dies
            threading.Thread(target=pump, args=(ffmpeg.stderr, "ffmpeg: "), daemon=True).start()
            if a.source == "picture" and a.sound == "random":
                threading.Thread(target=sounds.feeder(a.sounds or None, qo100_enc.ffmpeg_path(a.codec)), args=(ffmpeg.stdin, stop), daemon=True).start()
                say(f"music: random order from {len(sounds.list_sounds(a.sounds or None))} files")
            if a.source == "camera":
                threading.Thread(target=zoom_listener, args=(ffmpeg,), daemon=True).start()
            if a.source == "clock":
                feed = clock_card.frame_feeder(clock_card.ClockRenderer(a.callsign, a.locator), start_time, s["fps"])
                threading.Thread(target=feed, args=(ffmpeg.stdin, stop), daemon=True).start()
            while not stop.is_set() and runner.poll() is None and ffmpeg.poll() is None:
                time.sleep(0.1)
            if ffmpeg.poll() is not None and not stop.is_set() and runner.poll() is None:
                say(f"ERR ffmpeg stopped (exit {ffmpeg.returncode})")
                status = 1
    finally:
        stop.set()
        if runner.poll() is None and os.name != "nt":
            runner.send_signal(signal.SIGINT)   # on Windows the CTRL_BREAK reached the whole process group
        if ffmpeg is not None and ffmpeg.poll() is None:
            if ffmpeg.stdin:
                try:
                    ffmpeg.stdin.close()
                except OSError:
                    pass
            ffmpeg.terminate()
        try:
            runner.wait(timeout=12)
        except subprocess.TimeoutExpired:
            runner.kill()
    return status


if __name__ == "__main__":
    sys.exit(main())
