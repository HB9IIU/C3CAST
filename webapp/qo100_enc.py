"""Encoder strategy copied from HB9IIU/QOCAST (qo100_table.py, engine.build_ffmpeg_command, engine.melody_expression).

DATV-Easy V3.08 "All Automatic" picture sizes and audio rates, H.265 on NVENC (CBR, p7, low latency), native ffmpeg AAC-LC audio (mono below 1000 kS/s),
video bitrate = (mux - audio - 51520) / 1.12. The clock additionally uses QOCAST's tested per-profile tuning
(testcards/sbb_clock.qoweb.json: size, fps, video-rate stretch).

Differences from QOCAST, because the sink is the ESP32 and not a Pluto:
- the multiplex rate is 96.5 % of this channel's capacity (upstream tx_media.py margin; QOCAST sends the exact capacity),
  and the capacity is the one of tx_dvbs.py (normal frames, no pilots);
- the transport stream goes to stdout (for tx_dvbs.py --ts -) instead of UDP to the Pluto.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "host"))
import dvbs2  # noqa: E402
import paths  # noqa: E402

FFMPEG = paths.TOOLS / "ffmpeg" / "bin" / "ffmpeg.exe"     # GPL build: x264, x265, NVENC, VVenC, SVT-AV1, native aac (no FDK)
MUX_MARGIN = 0.965
OBS_PORT = 9001                       # OBS streams (SRT) to this port; the encoder listens on it
OBS_LATENCY_US = 500_000
SDT_PERIOD_S = 0.5
CLOCK_TUNING_FILE = paths.RESOURCE / "testcards" / "sbb_clock.qoweb.json"

# (SR kS/s, FEC) -> picture size (DATV-Easy / QOCAST) and audio (AAC-LC: kb/s and channels chosen for LC, mono below 1000 kS/s;
# QOCAST's HE-AAC v2 needed less). 125 kS/s is QOCAST's own choice (very little video).
_S = dict
QO100 = {
    (125, "1/2"): _S(size="640x360", audio_k=16, channels=1, pcr_ms=30, pat_s=0.45),
    (125, "2/3"): _S(size="640x360", audio_k=24, channels=1, pcr_ms=30, pat_s=0.45),
    (125, "3/4"): _S(size="640x360", audio_k=24, channels=1, pcr_ms=30, pat_s=0.45),
    (125, "4/5"): _S(size="640x360", audio_k=24, channels=1, pcr_ms=30, pat_s=0.45),
    (250, "1/2"): _S(size="854x480", audio_k=24, channels=1, pcr_ms=30, pat_s=0.45),
    (250, "2/3"): _S(size="960x540", audio_k=32, channels=1, pcr_ms=30, pat_s=0.4),
    (250, "3/4"): _S(size="960x540", audio_k=32, channels=1, pcr_ms=30, pat_s=0.4),
    (250, "4/5"): _S(size="960x540", audio_k=32, channels=1, pcr_ms=30, pat_s=0.4),
    (333, "1/2"): _S(size="960x540", audio_k=32, channels=1, pcr_ms=30, pat_s=0.4),
    (333, "2/3"): _S(size="1280x720", audio_k=32, channels=1, pcr_ms=20, pat_s=0.4),
    (333, "3/4"): _S(size="1280x720", audio_k=32, channels=1, pcr_ms=20, pat_s=0.4),
    (333, "4/5"): _S(size="1280x720", audio_k=32, channels=1, pcr_ms=20, pat_s=0.4),
    (500, "1/2"): _S(size="1280x720", audio_k=32, channels=1, pcr_ms=20, pat_s=0.4),
    (500, "2/3"): _S(size="1600x900", audio_k=48, channels=1, pcr_ms=20, pat_s=0.2),
    (500, "3/4"): _S(size="1600x900", audio_k=48, channels=1, pcr_ms=20, pat_s=0.2),
    (500, "4/5"): _S(size="1600x900", audio_k=48, channels=1, pcr_ms=20, pat_s=0.2),
    (1000, "1/2"): _S(size="1920x1080", audio_k=96, channels=2, pcr_ms=20, pat_s=0.1),
    (1000, "2/3"): _S(size="1920x1080", audio_k=96, channels=2, pcr_ms=20, pat_s=0.1),
    (1000, "3/4"): _S(size="1920x1080", audio_k=96, channels=2, pcr_ms=20, pat_s=0.1),
    (1000, "4/5"): _S(size="1920x1080", audio_k=128, channels=2, pcr_ms=20, pat_s=0.1),
}

# Notes of the testcard melody: (Hz, seconds). Volume steps up on each repeat so levels can be checked.
TESTCARD_MELODY = [(294, 0.20), (392, 0.40), (392, 0.20), (392, 0.20), (370, 0.20),
                   (330, 0.20), (294, 0.40), (262, 0.20), (247, 0.40), (294, 0.20)]
TESTCARD_MELODY_REST_S = 1.5
TESTCARD_MELODY_VOLUMES = [0.05, 0.25, 0.50, 0.75, 1.00]
_NOTE_FADE_S = 0.01


def melody_expression():
    """ffmpeg aevalsrc expression playing the testcard melody forever (generated live, never looped from a file)."""
    repeat_s = sum(d for _, d in TESTCARD_MELODY) + TESTCARD_MELODY_REST_S
    cycle_s = repeat_s * len(TESTCARD_MELODY_VOLUMES)
    u = f"mod(t,{repeat_s:g})"
    notes, start = [], 0.0
    for freq, duration in TESTCARD_MELODY:
        end = start + duration
        envelope = f"min(1,min(({u}-{start:g})/{_NOTE_FADE_S},({end:g}-{u})/{_NOTE_FADE_S}))"
        notes.append(f"gte({u},{start:g})*lt({u},{end:g})*{envelope}*sin(2*PI*{freq}*t)")
        start = end
    repeat = f"floor(mod(t,{cycle_s:g})/{repeat_s:g})"
    volume = "+".join(f"{v:g}*eq({repeat},{i})" for i, v in enumerate(TESTCARD_MELODY_VOLUMES))
    return f"({volume})*({'+'.join(notes)})"


CODECS = {"h264": "H.264", "h265": "H.265", "h266": "H.266", "av1": "AV1"}
_GPU_CPU = {"h264": ("h264_nvenc", "libx264"), "h265": ("hevc_nvenc", "libx265")}
_encoders = {}


def ffmpeg_path(codec="h265"):
    """A source-only VVC test override never changes the packaged runtime path."""
    override = os.environ.get("C3CAST_VVC_TEST_FFMPEG", "") if codec == "h266" and not paths.FROZEN else ""
    return Path(override) if override else FFMPEG


def require_vvc():
    """Fail before RF starts when the selected executable has no VVC encoder."""
    try:
        result = subprocess.run([str(ffmpeg_path("h266")), "-hide_banner", "-encoders"],
                                capture_output=True, text=True, timeout=15,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"Cannot check H.266 support: {exc}") from exc
    if result.returncode or not any(len(line.split()) > 1 and line.split()[1] == "libvvenc"
                                    for line in result.stdout.splitlines()):
        raise ValueError("H.266 needs an FFmpeg build with libvvenc. Select H.265 or install the C3CAST VVC build.")


def video_encoder(codec="h265"):
    """The NVIDIA encoder for H.264 or H.265 when this PC has a working one, otherwise the software one. Decided once per
    codec, silently, by a 0.2 s trial encode (a GPU-less PC lists NVENC too, but cannot use it).
    C3CAST_ENCODER=nvenc|software overrides."""
    gpu, cpu = _GPU_CPU[codec]
    forced = os.environ.get("C3CAST_ENCODER", "").strip().lower()
    if forced in ("nvenc", "software"):
        return gpu if forced == "nvenc" else cpu
    if codec not in _encoders:
        try:
            r = subprocess.run([str(FFMPEG), "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                                "color=black:s=256x256:r=30:d=0.2", "-c:v", gpu, "-f", "null", "-"],
                               capture_output=True, timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            _encoders[codec] = gpu if r.returncode == 0 else cpu
        except (OSError, subprocess.SubprocessError):
            _encoders[codec] = cpu
    return _encoders[codec]


def x265_preset(size):
    """Software encoding must keep up in real time on an ordinary PC: faster presets for bigger pictures."""
    width = int(size.split("x")[0])
    return "ultrafast" if width >= 1600 else "superfast" if width >= 1280 else "veryfast"


def clock_tuning(sr_ks, fec):
    """QOCAST's tested size/fps/rate for the SBB clock at this SR/FEC, or {} (125 kS/s was never tuned)."""
    try:
        entry = json.loads(CLOCK_TUNING_FILE.read_text())["profiles"].get(f"SR {sr_ks} / FEC {fec}")
    except (OSError, ValueError, KeyError):
        return {}
    return entry["tuning"] if entry and entry.get("passed") else {}


def settings(sr_ks, fec, tuning=None, codec="h265"):
    """Everything the ffmpeg command needs for one SR/FEC (tuning: size, fps, rate, multipass; may be empty)."""
    if codec not in CODECS:
        raise ValueError("unknown video codec")
    tuning = tuning or {}
    t = QO100[(sr_ks, fec)]
    cap = dvbs2.ts_rate(sr_ks * 1000, fec, "normal", False, "qpsk")
    mux = int(cap * MUX_MARGIN)
    video = (mux - t["audio_k"] * 1000 - 51520) / 1.12            # DATV-Easy V3.08 formulas
    bufsize = video / 4 + 180000
    encoder = {"h266": "libvvenc", "av1": "libsvtav1"}.get(codec) or video_encoder(codec)
    size = tuning.get("size") or t["size"]
    # QOCAST's video-rate stretch (up to 1.3) was tuned on NVENC, which undershoots on the static clock card. x265 follows
    # its target, so with the stretch video + audio could exceed the multiplex: software encoding uses the plain budget.
    rate = 0.8 if codec == "h266" else 0.9 if codec == "av1" else tuning.get("rate", 1.0) if encoder == "hevc_nvenc" else 1.0
    best = encoder == "hevc_nvenc" and best_supported()
    if best:
        bufsize = video                                                  # one second of video: delay does not matter
    return {"best": best, "codec": codec, "encoder": encoder, "size": size, "fps": tuning.get("fps", 30), "multipass": tuning.get("multipass", "disabled"),
            "capacity": cap, "muxrate": mux, "audio_k": t["audio_k"], "channels": t["channels"],
            "pcr_ms": t["pcr_ms"], "pat_s": t["pat_s"], "sdt_s": SDT_PERIOD_S,
            "video_bps": round(video * rate), "bufsize": round(bufsize * rate), "rate": rate}


# Picture sizes for moving video (camera, OBS), every codec: the operator's own table, mostly smaller than QO100, which the
# clock and still pictures keep (they leave much of the channel empty: there a smaller picture only loses detail).
MOVING_SOURCES = ("camera", "obs")
_FECS = ("1/2", "2/3", "3/4", "4/5")
MOVING_SIZES = {(sr, fec): size for sr, sizes in {
    125: ("640x360", "854x480", "854x480", "854x480"),
    250: ("854x480", "854x480", "854x480", "960x540"),
    333: ("854x480", "960x540", "1280x720", "1280x720"),
    500: ("1280x720", "1280x720", "1280x720", "1280x720"),
    1000: ("1280x720", "1600x900", "1600x900", "1600x900")}.items() for fec, size in zip(_FECS, sizes)}


def table_size(sr_ks, fec, source):
    """The picture size for this source before any test on this computer."""
    return (MOVING_SIZES if source in MOVING_SOURCES else {k: v["size"] for k, v in QO100.items()})[(sr_ks, fec)]


def capped_size(sr_ks, fec, size, source):
    """A size passed in the computer test, never bigger than the table size (an older test may have passed a bigger one)."""
    if size and source in MOVING_SOURCES:
        return min(size, table_size(sr_ks, fec, source), key=lambda v: int(v.split("x")[0]))
    return size


# Best quality, always, for H.265 on an NVIDIA card: the encoder looks ahead and works more carefully, at the price of about
# a second of delay.
_BEST_OPTIONS = ["-bf", "4", "-rc-lookahead", "32", "-multipass", "fullres"]
_best_ok = None


def best_supported():
    """Can this PC's graphics card do the best-quality settings? Older NVIDIA cards cannot. Decided once by a short trial encode."""
    global _best_ok
    if _best_ok is None:
        try:
            r = subprocess.run([str(FFMPEG), "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "color=black:s=256x256:r=30:d=2",
                                "-c:v", "hevc_nvenc", "-preset:v", "p7", "-tune:v", "hq", "-b_ref_mode", "middle", *_BEST_OPTIONS,
                                "-f", "null", "-"], capture_output=True, timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            _best_ok = r.returncode == 0
        except (OSError, subprocess.SubprocessError):
            _best_ok = False
    return _best_ok


def plan(sr_ks, fec, source, codec="h265", picture=None, size=None, boost=1.0):
    s = source_settings(source, sr_ks, fec, codec, picture, size, boost)
    return {"capacity_kbps": round(s["capacity"] / 1000), "mux_kbps": round(s["muxrate"] / 1000), "size": s["size"], "fps": s["fps"],
            "video_kbps": round(s["video_bps"] / 1000), "audio_kbps": s["audio_k"], "rate": s["rate"],
            "audio": "AAC-LC", "channels": s["channels"], "codec": CODECS[codec],
            "encoder": "GPU" if s["encoder"].endswith("_nvenc") else "software"}


def source_settings(source, sr_ks, fec, codec="h265", picture=None, size=None, boost=1.0):
    """Encoding settings for a picture, clock or camera source. A picture (path) that is smaller than the table size is never
    enlarged: it sits at its own size on a 16:9 canvas (s["still"] == "pad"); a bigger one is shrunk to the table size ("fit").
    size: for the camera, OBS or the clock, the picture size this PC passed in the computer test (camera_test.py) instead of the table size."""
    s = settings(sr_ks, fec, clock_tuning(sr_ks, fec) if source == "clock" else None, codec)
    if source in MOVING_SOURCES:
        s["size"], size = table_size(sr_ks, fec, source), capped_size(sr_ks, fec, size, source)
    if source == "picture" and picture:
        # size: the biggest picture size this PC passed in the computer test; a bigger picture is shrunk to it, a smaller one keeps its own size
        s["size"], s["still"] = still_size(size or s["size"], picture_dimensions(picture))
    elif source == "picture" and size:
        s["size"] = size
    if source in ("camera", "obs", "clock") and size:
        s["size"] = size
    if source in ("camera", "obs", "clock") and boost and abs(boost - 1.0) > 1e-6:
        # the computer test found spare room in the channel: more video bitrate (camera_test.py checked that it still fits)
        s["video_bps"], s["bufsize"] = round(s["video_bps"] * boost), round(s["bufsize"] * boost)
        s["rate"] = round(s["rate"] * boost, 3)
    if s["best"]:
        s["bufsize"] = s["video_bps"]                      # also after a raised video rate
    return s


FFPROBE = FFMPEG.with_name("ffprobe.exe")
_dimensions = {}


def picture_dimensions(path):
    """(width, height) of an image file, or None when it cannot be read. Remembered per file and modification time."""
    try:
        key = (str(path), os.path.getmtime(path))
    except OSError:
        return None
    if key not in _dimensions:
        found = None
        try:
            out = subprocess.run([str(FFPROBE), "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height", "-of", "csv=p=0", str(path)],
                                 capture_output=True, text=True, timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip()
            w, h = (int(v) for v in out.split(",")[:2])
            found = (w, h) if w > 0 and h > 0 else None
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        _dimensions[key] = found
    return _dimensions[key]


def still_size(table_size, dimensions):
    """(canvas size, how) for a still picture; the canvas is always 16:9, which every receiver expects.
    "pad": the picture fits inside the table size, so it is never enlarged: it sits at its own size on the smallest 16:9 canvas
    that holds it, with black bars where its shape differs. "fit": it is bigger, so it is shrunk to fit the table size (black bars too)."""
    tw, th = (int(v) for v in table_size.split("x"))
    if not dimensions:
        return table_size, "fit"
    w, h = dimensions
    if w <= tw and h <= th:
        ch = -(-max(h, -(-w * 9 // 16)) // 2) * 2              # the canvas height, even, at least the picture's
        cw = -(-(ch * 16) // 9 // 2) * 2                        # the width for 16:9, even
        while cw < w:
            cw += 2
        if cw <= tw and ch <= th:
            return f"{cw}x{ch}", "pad"
    return table_size, "fit"


def _video_options(s, size, video, extra):
    """QOCAST's options for each encoder. H.264 and H.265: GOP of 100 frames at 30 fps and constant rate."""
    gop = str(round(100 * s["fps"] / 30))
    if s["encoder"] == "libvvenc":
        return ["-c:v", "libvvenc", *size, "-r", str(s["fps"]), "-pix_fmt", "yuv420p10le",
                "-preset", "faster", "-period", "2", "-b:v", video,
                "-maxrate", str((3 * int(video) + 1) // 2), "-bufsize", str(s["bufsize"])]
    if s["encoder"] == "libsvtav1":
        # variable bitrate: QOCAST measured that SVT-AV1's constant-rate low-delay mode does not hold the rate
        return ["-c:v", "libsvtav1", *size, "-r", str(s["fps"]), "-pix_fmt", "yuv420p", "-preset", "8",
                "-g", str(2 * s["fps"]), "-b:v", video]
    if s["encoder"] == "libx264":
        return ["-c:v", "libx264", *size, "-r", str(s["fps"]), "-profile:v", "main", "-pix_fmt", "yuv420p",
                "-preset", "veryfast", "-tune", "zerolatency",
                "-b:v", video, "-minrate", video, "-maxrate", video, "-bufsize", str(s["bufsize"]),
                "-x264-params", f"keyint={gop}:min-keyint={gop}:nal-hrd=cbr:force-cfr=1"]
    if s["encoder"] in ("h264_nvenc", "hevc_nvenc"):
        best = s.get("best")
        return ["-c:v", s["encoder"], *size, "-r", str(s["fps"]),
                "-b_ref_mode", "middle" if best else "disabled", "-profile:v", "main", "-pix_fmt", "yuv420p",
                "-preset:v", "p7", "-tune:v", "hq" if best else "ll", "-rc:v", "cbr", "-g", gop,
                "-b:v", video, "-minrate", video, "-maxrate", str(int(video) + 1),
                "-bufsize", str(s["bufsize"]), *(_BEST_OPTIONS if best else extra)]
    return ["-c:v", "libx265", *size, "-r", str(s["fps"]), "-profile:v", "main", "-pix_fmt", "yuv420p",
            "-preset", x265_preset(s["size"]), "-tune", "zerolatency",
            "-b:v", video, "-maxrate", video, "-bufsize", str(s["bufsize"]),
            "-x265-params", f"keyint={gop}:min-keyint={gop}:scenecut=0:log-level=error"]


def ffmpeg_command(s, inputs, service_name, provider, video_filter=None, audio_filter="lowpass=20000", interactive=False):
    """QOCAST's build_ffmpeg_command, with the transport stream on stdout. ``inputs`` must give video then audio.
    video_filter: a -vf chain that sets the picture size (stills); without it the frames are scaled with -s like QOCAST.
    interactive: ffmpeg reads commands on its standard input while it runs (the camera's live zoom); otherwise it never reads it."""
    video = str(s["video_bps"])
    size = ["-vf", video_filter] if video_filter else ["-s", s["size"]]
    extra = [] if s["multipass"] == "disabled" else ["-multipass", s["multipass"]]
    return [
        str(ffmpeg_path(s.get("codec", "h265"))), *([] if interactive else ["-nostdin"]), "-hide_banner", "-loglevel", "warning",
        *inputs,
        *_video_options(s, size, video, extra),
        "-c:a", "aac", "-profile:a", "aac_low",
        *(["-af", audio_filter] if audio_filter else []), "-ac", str(s["channels"]), "-b:a", f"{s['audio_k']}k",
        "-ar", "48000", "-pcr_period", str(s["pcr_ms"]),
        "-pat_period", str(s["pat_s"]), "-sdt_period", str(s["sdt_s"]),
        "-max_delay", "1600000", "-mpegts_original_network_id", "100",
        "-mpegts_transport_stream_id", "1", "-mpegts_service_id", "1",
        "-mpegts_pmt_start_pid", "4096", "-mpegts_start_pid", "256",
        "-streamid", "0:256", "-streamid", "1:257",
        "-metadata", f"service_provider={provider}",
        "-metadata", f"service_name={service_name}",
        "-mpegts_flags", "system_b", "-flush_packets", "1",
        "-f", "mpegts", "-muxrate", str(s["muxrate"]), "-",
    ]
