"""Small web UI around host/tx_dvbs.py: pick a picture, symbol rate, FEC and level, then Start/Stop.

Fixed on purpose: 2405.000 MHz, DVB-S2 QPSK, no PA (--pa-enable is never passed), localhost only.
Run:  .venv-host\\Scripts\\python.exe webapp\\app.py   then open http://127.0.0.1:5000
"""
import atexit
import collections
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from flask import Flask, Response, abort, jsonify, render_template, request, send_from_directory, stream_with_context

APP_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(APP_DIR))
import bandplan  # noqa: E402
import camera  # noqa: E402
import camera_test  # noqa: E402
import sounds  # noqa: E402
import obs_receiver  # noqa: E402
import debug  # noqa: E402
import tuner_assignment  # noqa: E402
import paths  # noqa: E402
import qo100_enc  # noqa: E402
import flasher  # noqa: E402
import version  # noqa: E402
import receivers  # noqa: E402
from window_session import WindowLease
from cpu_load import CpuLoad

PICTURES = Path(os.environ.get("DATV_PICTURES", paths.DATA / "pictures"))
CONFIG = paths.DATA / "config.json"                    # remembered board: {"port": "COM4", "serial": "<USB serial number>"}
FREQ_DEFAULT = "2405.000"                           # uplink MHz until you choose another
FREQ_MIN, FREQ_MAX = 2300.0, 2450.0                 # the firmware refuses anything outside; the whole signal must fit
SYMBOL_RATES = (125000, 250000, 333000, 500000, 1000000)
FECS = ("1/2", "3/5", "2/3", "3/4", "4/5")      # lower FEC: less signal needed (small dishes), less bitrate; the default stays 3/4
LEVEL_HARD_MIN, LEVEL_HARD_MAX = 1, 480            # the firmware's own range; zero is never sent (the firmware would pick a strong automatic level)
LEVEL_LIMITS_DEFAULT = (15, 100)                    # each user sets their own lowest and highest level on the Setup page
MAX_SECONDS = 3600                                  # safety cap: a forgotten tab cannot transmit forever
EXTS = {".png", ".jpg", ".jpeg"}

app = Flask(__name__, template_folder=str(paths.RESOURCE / "templates"), static_folder=str(paths.RESOURCE / "static"))
WINDOW = WindowLease()
CPU = CpuLoad()
lock = threading.Lock()
conn = {"connected": False, "port": "", "serial": "", "info": "", "how": "", "candidates": [], "tried": []}
tx = {"state": "idle", "proc": None, "t0": 0.0, "log": collections.deque(maxlen=60),
      "error": "", "buffer": "", "packets": "", "stopping": False, "settings": None,
      "stream": "", "buf_lo": None, "pad": 0.0, "pad_bad": 0, "underruns": 0, "pk": None, "end": None, "lag": (0.0, 0.0),
      "hist": collections.deque(maxlen=90), "events": collections.deque(maxlen=80), "flags": set(), "under_seen": 0}
flash = {"state": "idle", "port": "", "log": collections.deque(maxlen=40), "percent": 0, "error": "", "result": ""}


def probe(port):
    """Send the read-only INFO query; return the firmware's ESP32DATV line or ''. DTR/RTS stay low so the C3 is not reset."""
    import serial
    s = serial.Serial()
    s.port, s.baudrate, s.timeout = port, 115200, 0.2
    s.dtr = s.rts = False
    started = time.perf_counter()
    try:
        s.open()
        buf = b""
        for _ in range(3):
            s.write(b"\nINFO\n")
            t0 = time.time()
            while time.time() - t0 < 0.6 and b"ESP32DATV " not in buf:
                buf += s.read(256)
            if b"ESP32DATV " in buf:
                break
        line = next((l for l in buf.decode(errors="replace").splitlines() if l.startswith("ESP32DATV ")), "")
        debug.log("BOARD", f"{port}: " + (f"answers '{line}'" if line else f"opened, but no answer ({len(buf)} bytes received)") + f" ({debug.ms(started)})")
        return line
    except (serial.SerialException, OSError) as error:
        debug.log("BOARD", f"{port}: cannot be used, another program may hold it: {error} ({debug.ms(started)})")
        return ""
    finally:
        s.close()


def load_config():
    try:
        return json.loads(CONFIG.read_text())
    except (OSError, ValueError):
        return {}


def write_config(**changes):
    """Merge into config.json (board and setup values live together); a None value removes the key."""
    cfg = load_config()
    for k, v in changes.items():
        if v is None:
            cfg.pop(k, None)
        else:
            cfg[k] = v
    CONFIG.write_text(json.dumps(cfg, indent=2))


def save_config(port, serial_number):
    write_config(port=port, serial=serial_number)


SETUP_DEFAULTS = {"callsign": "NOCALL", "locator": "JNxxyy", "clock_ahead": 5.0, "marquee": True, "banner": True, "local_time": False,
                  "level_min": LEVEL_LIMITS_DEFAULT[0], "level_max": LEVEL_LIMITS_DEFAULT[1]}      # a fresh install: everyone sets their own on the Setup page


def get_setup():
    cfg = load_config()
    return {k: cfg.get(k, v) for k, v in SETUP_DEFAULTS.items()}


def look_of(setup):
    """What is drawn on the camera picture (the Setup page options)."""
    return {key: setup[key] for key in ("banner", "marquee", "local_time")}


def whole(value):
    """A whole number from a number or text; 15.5 is refused, not cut to 15."""
    number = float(value)
    if not number.is_integer():
        raise ValueError("not a whole number")
    return int(number)


def level_limits():
    """(lowest, highest) output level this user allows, from the Setup page. Levels below about 15 show a spike in the middle of the
    signal; above about 250 it is distorted. Bad values in config.json fall back to the defaults."""
    setup = get_setup()
    try:
        lo, hi = whole(setup["level_min"]), whole(setup["level_max"])
    except (TypeError, ValueError):
        return LEVEL_LIMITS_DEFAULT
    return (lo, hi) if LEVEL_HARD_MIN <= lo <= hi <= LEVEL_HARD_MAX else LEVEL_LIMITS_DEFAULT


def setup_ready():
    """False while callsign or locator are still the fresh-install placeholders: nobody transmits as NOCALL."""
    setup = get_setup()
    return (setup["callsign"].strip().upper() not in ("", SETUP_DEFAULTS["callsign"])
            and setup["locator"].strip().lower() != SETUP_DEFAULTS["locator"].lower())


def get_freq():
    return load_config().get("freq", FREQ_DEFAULT)


def check_freq(value, sr):
    """(uplink MHz as text with 3 decimals, error). The signal is about 1.35 x the symbol rate wide and must fit inside the band."""
    try:
        f = round(float(str(value).strip().replace(",", ".")), 3)
    except ValueError:
        return None, "frequency must be a number in MHz"
    half = sr * 1.35 / 2e6                              # MHz
    if not FREQ_MIN + half <= f <= FREQ_MAX - half:
        return None, f"frequency must be {FREQ_MIN + half:.3f} to {FREQ_MAX - half:.3f} MHz at this symbol rate"
    return f"{f:.3f}", ""


def check_setup(d):
    """Return (clean values, error text). Callsign and locator end up on the card, so keep them to plain characters."""
    callsign = str(d.get("callsign", "")).strip().upper()
    locator = str(d.get("locator", "")).strip()
    try:
        ahead = float(d.get("clock_ahead", get_setup()["clock_ahead"]))      # not on the Setup page any more: the saved value stays
    except (TypeError, ValueError):
        return None, "lead time must be a number"
    if not re.fullmatch(r"[A-Z0-9/]{3,12}", callsign):
        return None, "callsign: 3-12 letters, digits or /"
    if not re.fullmatch(r"[A-Ra-r]{2}[0-9]{2}([A-Xa-x]{2}([0-9]{2})?)?", locator):
        return None, "locator: like JN36 or JN36kl"
    if not 0 <= ahead <= 30:
        return None, "lead time: 0 to 30 seconds"
    current = get_setup()
    return {"callsign": callsign, "locator": locator[:2].upper() + locator[2:4] + locator[4:6].lower() + locator[6:], "clock_ahead": ahead,
            **{key: d.get(key, current[key]) is True for key in ("marquee", "banner", "local_time")}}, ""


def check_limits(d):
    """(lowest, highest, error) for the output level limits popup."""
    try:
        lo, hi = whole(d.get("level_min")), whole(d.get("level_max"))
    except (TypeError, ValueError):
        return None, None, "output level limits must be whole numbers"
    if not LEVEL_HARD_MIN <= lo <= hi <= LEVEL_HARD_MAX:
        return None, None, f"output level limits: {LEVEL_HARD_MIN} to {LEVEL_HARD_MAX}, and the lowest must not be above the highest"
    return lo, hi, ""


def espressif_ports():
    """Only Espressif native-USB ports (VID 303A) are ever touched: other COM ports may be radios or Bluetooth."""
    from serial.tools import list_ports
    return {p.device: p.serial_number or "" for p in list_ports.comports() if p.vid == 0x303A}


def found(port, serial_number, info, how):
    return {"connected": True, "port": port, "serial": serial_number, "info": info, "how": how, "candidates": []}


def find_esp():
    """1) saved port  2) saved USB serial number on whatever COM it has now  3) scan every Espressif port.
    One answering board is saved to config.json; several are returned as candidates for the user to choose."""
    ports = espressif_ports()
    cfg = load_config()
    tried = []
    saved_port, saved_serial = cfg.get("port"), cfg.get("serial")
    if saved_port in ports and (not saved_serial or ports[saved_port] == saved_serial):
        tried.append(saved_port)
        info = probe(saved_port)
        if info:
            return found(saved_port, ports[saved_port], info, "saved port")
    if saved_serial:
        for port, ser in ports.items():
            if ser == saved_serial and port not in tried:
                tried.append(port)
                info = probe(port)
                if info:
                    save_config(port, ser)
                    return found(port, ser, info, "saved serial number, new port")
    answering = []
    for port, ser in ports.items():
        if port in tried:                       # already probed above and did not answer
            continue
        info = probe(port)
        if info:
            answering.append({"port": port, "serial": ser, "info": info})
    if len(answering) == 1:
        a = answering[0]
        save_config(a["port"], a["serial"])
        return found(a["port"], a["serial"], a["info"], "scan, saved")
    missing = bool(saved_serial) and saved_serial not in ports.values()
    return {"connected": False, "port": "", "serial": "", "info": "", "how": "", "candidates": answering,
            "tried": sorted(ports), "saved": {"port": saved_port, "serial": saved_serial} if saved_serial else None,
            "saved_missing": missing}


def list_pictures():
    PICTURES.mkdir(parents=True, exist_ok=True)
    return sorted(p.name for p in PICTURES.iterdir() if p.suffix.lower() in EXTS and p.is_file())


PAD_WARNING = 0.12              # more padding than this for 2 reports in a row (normal is about 5 %): the encoder is not keeping up
WARMUP_S = 30                  # after going on air the encoder and the receivers settle: no lag or padding warning yet
LAG_MIN_S = 2                   # a smaller lag of the encoder's input is not worth a warning
LAG_SHOWN_S = 20                # an ffmpeg "lag of" report stays in the message box this long
BUFFER_LOW = 300                # ESP buffer pairs: the target is 2500..7000


def explain(error, log):
    """An error of the transmitter in plain words."""
    text = "\n".join(log) + "\n" + (error or "")
    port = re.search(r"could not open port '(\w+)'", text)
    if port and ("Access is denied" in text or "PermissionError" in text):
        return (f"{port.group(1)} is used by another program (a serial monitor, DishCombiner or a second C3CAST, for example). "
                "Close it, then press Start again.")
    if "does not answer INFO" in text:
        return "The board does not answer. Unplug it and plug it in again, or flash the firmware with the Flash button."
    if "could not open port" in text:
        return "The board's USB port cannot be opened. Is it still plugged in? Press Check."
    if "ffmpeg not found" in text:
        return "ffmpeg is missing from the C3CAST folder (tools/ffmpeg/bin). Install C3CAST again."
    if "ffmpeg stopped" in text and "obs:" in text:
        return "OBS stopped sending, so the transmission ended. Start Streaming in OBS again, then press Start."
    if (e := re.search(r"ffmpeg stopped \(exit (-?\d+)\)", text)):
        return f"The video encoder stopped (exit {e.group(1)}). Details below."
    if "H.266 needs" in text:
        return "This ffmpeg cannot encode H.266. Choose H.265."
    return error or ""


def warming_up():
    """True in the first seconds on air (the caller holds the lock)."""
    return bool(tx["t0"]) and tx["state"] == "transmitting" and time.time() - tx["t0"] < WARMUP_S


def _event(level, text):
    """One line of the event list (the caller holds the lock). The same text twice in a row is kept once."""
    if tx["events"] and tx["events"][-1]["text"] == text:
        return
    tx["events"].append(dict(time=time.strftime("%H:%M:%S"), level=level, text=text))


def _health_events():
    """Events for the changes of the health of a transmission (the caller holds the lock)."""
    lag, seen = tx["lag"]
    now = {
        "lag": time.time() - seen < LAG_SHOWN_S and lag >= LAG_MIN_S and not warming_up(),
        "pad": tx["pad_bad"] >= 2 and not warming_up(),
        "low": tx["buf_lo"] is not None and tx["buf_lo"] < BUFFER_LOW,
    }
    words = {"lag": (f"The encoder is {lag:.0f} s behind real time", "The encoder has caught up"),
             "pad": (f"Padding is high ({tx['pad'] * 100:.0f} %, normal is about 5 %): the encoder is struggling", "Padding is back to normal"),
             "low": ("The board's buffer is running low", "The board's buffer has recovered")}
    for key, active in now.items():
        if active and key not in tx["flags"]:
            tx["flags"].add(key)
            _event("warn", words[key][0])
        elif not active and key in tx["flags"]:
            tx["flags"].discard(key)
            _event("ok", words[key][1])
    if tx["underruns"] > tx["under_seen"]:
        _event("warn", f"The board ran out of data ({tx['underruns']} time(s) so far): the picture may glitch")
        tx["under_seen"] = tx["underruns"]


def build_messages():
    """The few plain-language lines of the message box (the caller holds the lock). level: ok, warn, bad or info."""
    out, state = [], tx["state"]
    s = tx["settings"] or {}
    head = tx["stream"].split(", mux")[0] if tx["stream"] else ""
    if state == "error":
        out.append(("bad", explain(tx["error"], tx["log"]) or "The transmission stopped."))
    elif state == "starting":
        joined = "\n".join(tx["log"])
        if "calibration" in joined:
            out.append(("ok", "Board opened and set up"))
        if head:
            out.append(("ok", "Encoder: " + head))
        out.append(("info", "Starting: waiting for the first symbols..."))
    elif state in ("transmitting", "stopping"):
        sr, fec = s.get("sr"), s.get("fec")
        line = ("On air" if state == "transmitting" else "Stopping")
        if s:
            line += f" · {s.get('freq')} MHz · {int(sr) // 1000} kS/s · FEC {fec}"
        out.append(("info", line + (f" · {head}" if head else "")))
        if receivers.is_local():
            out.append(("info", "Local mode: your receiver hears only your own transmitter."))
        if tx["underruns"]:
            out.append(("warn", f"The board ran out of data {tx['underruns']} time(s), so the picture may glitch. "
                                "Use a lighter codec or a lower symbol rate."))
        elif tx["buf_lo"] is not None and tx["buf_lo"] < BUFFER_LOW:
            out.append(("warn", "The board's buffer is running low: the PC is not keeping up."))
        elif tx["buf_lo"] is not None:
            out.append(("ok", "Board buffer healthy"))
        lag, seen = tx["lag"]
        if warming_up():
            out.append(("info", "Starting up: the encoder and the receivers need a few seconds to settle."))
        elif time.time() - seen < LAG_SHOWN_S and lag >= LAG_MIN_S:
            out.append(("warn", f"The encoder is {lag:.0f} seconds behind real time: this PC cannot keep up with this codec. "
                                "Use H.264 or H.265 (GPU), a lower symbol rate, or close other programs."))
        elif tx["pad_bad"] >= 2 and not warming_up():
            out.append(("warn", f"The encoder is not keeping up ({tx['pad'] * 100:.0f} % padding, normal is about 5 %). "
                                "Use H.264 or H.265 (GPU), or close other programs."))
        elif tx["pk"] and not warming_up():
            out.append(("ok", f"Encoder keeping up ({tx['pad'] * 100:.0f} % padding)"))
    elif tx["end"]:
        underruns, late = tx["end"]
        out.append(("warn" if underruns else "ok", "Transmission ended" + (f": the board ran out of data {underruns} time(s)." if underruns else ".")))
    if s.get("source") == "obs" and state in ("starting", "transmitting") and not (tx["pk"] and tx["pk"][0]):
        out.append(("info", "Waiting for the first picture from OBS..."))
    return [dict(level=level, text=text) for level, text in out]


def reader(proc):
    for line in proc.stdout:
        debug.log("TX", line.rstrip())
        line = line.rstrip()
        if not line:
            continue
        with lock:
            tx["log"].append(line)
            m = re.search(r"ESP buffer (\d+)\.\.(\d+) pairs, TS packets: (\d+) from the source, (\d+) null(?:, underruns (\d+))?", line)
            if m:
                tx["buffer"] = f"{m.group(1)}..{m.group(2)} pairs"
                tx["packets"] = f"{m.group(3)} picture / {m.group(4)} null"
                source, nulls = int(m.group(3)), int(m.group(4))
                if tx["pk"]:                                    # the share of padding in the last two seconds
                    ds, dn = source - tx["pk"][0], nulls - tx["pk"][1]
                    tx["pad"] = dn / (ds + dn) if ds + dn > 0 else 0.0
                    tx["pad_bad"] = tx["pad_bad"] + 1 if tx["pad"] > PAD_WARNING else 0
                tx["pk"] = (source, nulls)
                tx["buf_lo"] = int(m.group(1)) if int(m.group(1)) < 10 ** 8 else None
                if m.group(5) is not None:
                    tx["underruns"] = int(m.group(5))
                tx["hist"].append([tx["buf_lo"], int(m.group(2)), round(tx["pad"] * 100, 1) if tx["pk"] and tx["pad_bad"] >= 0 else None])
                _health_events()
            elif (g := re.search(r"after a lag of ([\d.]+)s", line)):      # ffmpeg: its input arrived late, the encoder is behind real time
                tx["lag"] = (float(g.group(1)), time.time())
                _health_events()
            elif re.match(r"(clock|picture|camera): ", line):
                tx["stream"] = line.split(": ", 1)[1]
                _event("info", "Encoder started: " + tx["stream"].split(", mux")[0])
            elif line.startswith("calibration "):
                _event("info", "Board opened and set up")
            elif line.startswith("ffmpeg: "):                       # anything else ffmpeg says
                if "Svt[info]" in line or "SVT [" in line:          # the AV1 encoder's start-up report: in the raw output only
                    pass
                elif "private data stream" in line:
                    _event("info", "AV1 is sent as private data: only receivers that know AV1 (like C3CAST's) can show it")
                else:
                    _event("info", ("ffmpeg: " + line[8:].strip())[:140])
            elif "TX END" in line and (e := re.search(r"underruns=(\d+) late_slots=(\d+)", line)):
                tx["end"] = (int(e.group(1)), int(e.group(2)))
                _event("warn" if tx["end"][0] else "info",
                       "Transmission ended" + (f": the board ran out of data {tx['end'][0]} time(s)" if tx["end"][0] else ""))
            elif line.startswith("OK QPSKT") and tx["state"] == "starting":
                tx["state"] = "transmitting"
                tx["t0"] = time.time()
                _event("ok", "Transmission started" + (" (Local mode)" if receivers.is_local() else ""))
            elif line.startswith("ERR") or "Traceback" in line:
                tx["error"] = line
    rc = proc.wait()
    try:
        proc.stdin.close()                                # the pipe the zoom commands went through
    except (OSError, ValueError, AttributeError):
        pass
    obs.forward_to(None)                                    # the OBS relay has no reader any more
    with lock:
        if rc and not tx["stopping"] and not tx["error"]:
            tx["error"] = f"transmitter exited with code {rc}"
        tx["state"] = "error" if tx["error"] and not tx["stopping"] else "idle"
        if tx["state"] == "error":
            _event("bad", explain(tx["error"], tx["log"]) or "The transmission stopped")
        tx["proc"] = None
        tx["stopping"] = False


def stop_tx(wait=10.0):
    debug.log("TX", f"stop requested (state {tx['state']})")
    with lock:
        proc = tx["proc"]
        if proc is None:
            return False
        tx["stopping"] = True
        tx["state"] = "stopping"
        _event("info", "Stop requested")
    try:
        proc.send_signal(signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGINT)
        proc.wait(timeout=wait)
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
    except OSError:
        pass
    return True


atexit.register(stop_tx, 5.0)
atexit.register(camera.stop_previews)
camtest = camera_test.CameraTest()
atexit.register(camtest.stop)
obs = obs_receiver.ObsReceiver(qo100_enc.OBS_PORT, qo100_enc.FFMPEG, qo100_enc.OBS_LATENCY_US)
atexit.register(obs.stop)


@app.context_processor
def inject_version():
    return {"app_name": version.APP_NAME, "app_version": version.__version__,
            "single_window": app.config.get('SINGLE_WINDOW', False)}


@app.before_request
def same_origin_only():
    """Only this page may drive the transmitter: block cross-site requests to localhost."""
    if request.method == "POST":
        origin = request.headers.get("Origin")
        if origin and origin.split("://", 1)[-1] != request.host:
            abort(403)
        if not request.is_json:
            abort(415)


@app.before_request
def controlling_window_only():
    if not app.config.get('SINGLE_WINDOW'):
        return
    if request.path in ('/api/window/claim', '/api/window/state', '/api/bye'):
        return
    if request.method == 'POST' or request.path == '/api/receivers':
        if not WINDOW.owns(request.headers.get('X-C3CAST-Window', '')):
            return jsonify(error='C3CAST is controlled by another window'), 409


@app.before_request
def page_seen():
    """Any request from a page counts as 'someone is looking' (the page polls /api/status every second)."""
    if request.path != "/api/bye" and (not app.config.get('SINGLE_WINDOW')
                                      or WINDOW.owns(request.headers.get('X-C3CAST-Window', ''))):
        WATCH["seen"] = time.time()


@app.get('/api/window/state')
def window_state():
    return jsonify(occupied=WINDOW.occupied())


@app.post('/api/window/claim')
def window_claim():
    if not app.config.get('SINGLE_WINDOW'):
        return jsonify(ok=True, guarded=False)
    token = (request.get_json(silent=True) or {}).get('token')
    if not WINDOW.claim(token):
        return jsonify(error='C3CAST is already open in another window'), 409
    WATCH.update(seen=time.time(), bye=0.0)
    return jsonify(ok=True, guarded=True)


@app.post('/api/window/ping')
def window_ping():
    if not WINDOW.owns(request.headers.get('X-C3CAST-Window', ''), renew=True):
        return jsonify(error='Window no longer controls C3CAST'), 409
    return jsonify(ok=True)


@app.post("/api/bye")
def api_bye():
    """The page is closing (pagehide). A reload or the Setup link comes back within seconds and cancels this."""
    token = (request.get_json(silent=True) or {}).get('window_token', '')
    if not app.config.get('SINGLE_WINDOW') or WINDOW.release(token):
        WATCH["bye"] = time.time()
    return "", 204


def last_settings():
    """What was set when the last transmission started (source, picture, camera, symbol rate, FEC, codec, level): the page opens with it.
    Anything that is not valid any more is left out."""
    saved = load_config().get("last")
    saved = saved if isinstance(saved, dict) else {}
    good = {}
    if saved.get("source") in ("picture", "clock", "camera", "obs"):
        good["source"] = saved["source"]
    if saved.get("sr") in SYMBOL_RATES:
        good["sr"] = saved["sr"]
    if saved.get("fec") in FECS:
        good["fec"] = saved["fec"]
    if saved.get("codec") in qo100_enc.CODECS:
        good["codec"] = saved["codec"]
    if isinstance(saved.get("level"), int) and not isinstance(saved.get("level"), bool):
        good["level"] = saved["level"]
    for key in ("picture", "camera"):
        if isinstance(saved.get(key), str) and saved[key]:
            good[key] = saved[key]
    return good


@app.get("/")
def index():
    return render_template("index.html", last=last_settings(), rates=SYMBOL_RATES, fecs=FECS, freq=get_freq(),
                           lmin=level_limits()[0], lmax=level_limits()[1], ldef=level_limits()[0], level_min=level_limits()[0], max_seconds=MAX_SECONDS,
                           setup_ready=setup_ready())


@app.get("/pictures/<path:name>")
def picture(name):
    if name not in list_pictures():
        abort(404)
    return send_from_directory(PICTURES, name)


@app.get("/api/connection")
def api_connection():
    """Check for the board. Not while a transmission owns the port; the result of the last check is returned then."""
    with lock:
        if tx["proc"] is not None or tx["state"] in ("starting", "stopping") or flash["state"] == "flashing":
            return jsonify(**conn, busy=True)
    started = time.perf_counter()
    debug.log("BOARD", "checking; Espressif ports: " + (", ".join(f"{p} ({s})" for p, s in espressif_ports().items()) or "none") + f"; saved: {load_config().get('port') or '-'}")
    result = find_esp()
    debug.log("BOARD", (f"connected on {result['port']} ({result['how']})" if result["connected"] else f"not connected, {len(result['candidates'])} candidate(s)") + f" ({debug.ms(started)})")
    with lock:
        conn.update({"tried": [], **result})
    return jsonify(**{"tried": [], **result}, busy=False)


@app.post("/api/connection/choose")
def api_connection_choose():
    """Several boards answered: the user picks one; it is probed again, then remembered."""
    port = (request.get_json(silent=True) or {}).get("port", "")
    ports = espressif_ports()
    if port not in ports:
        return jsonify(error="not an Espressif port"), 400
    info = probe(port)
    if not info:
        return jsonify(error="no answer from that port"), 409
    save_config(port, ports[port])
    with lock:
        conn.update({"tried": [], **found(port, ports[port], info, "chosen, saved")})
    return jsonify(ok=True)


@app.post("/api/connection/forget")
def api_connection_forget():
    """Setup page: drop the remembered board so the next check scans again."""
    with lock:
        if tx["proc"] is not None or tx["state"] in ("starting", "stopping"):
            return jsonify(error="stop the transmission first"), 409
        conn.update({"connected": False, "port": "", "serial": "", "info": "", "how": "", "candidates": [], "tried": []})
    write_config(port=None, serial=None)
    return jsonify(ok=True)


@app.get("/help")
def help_page():
    return render_template("help.html")


@app.get("/setup")
def setup_page():
    return render_template("setup.html")


@app.get("/api/setup")
def api_setup_get():
    cfg = load_config()
    return jsonify(**get_setup(), board={"port": cfg.get("port", ""), "serial": cfg.get("serial", "")})


@app.post("/api/level-limits")
def api_level_limits():
    """The popup next to the Level slider: the user's lowest and highest output level. Zero is never a limit: it means Off."""
    lo, hi, error = check_limits(request.get_json(silent=True) or {})
    if error:
        return jsonify(error=error), 400
    write_config(level_min=lo, level_max=hi)
    return jsonify(ok=True, level_min=lo, level_max=hi)


@app.post("/api/setup")
def api_setup_set():
    clean, error = check_setup(request.get_json(silent=True) or {})
    if error:
        return jsonify(error=error), 400
    write_config(**clean)
    return jsonify(ok=True, **clean)


_clock_cache = {}


@app.get("/api/clock-preview.png")
def api_clock_preview():
    """One frame of the SBB clock card with the saved callsign and locator, as it would be transmitted now."""
    import io
    import clock_card
    from flask import Response
    setup = get_setup()
    key = (setup["callsign"], setup["locator"])
    if _clock_cache.get("key") != key:
        _clock_cache.update(key=key, renderer=clock_card.ClockRenderer(*key))
    clock_card.CLOCK_AHEAD_SECONDS = setup["clock_ahead"]
    buf = io.BytesIO()
    _clock_cache["renderer"].frame(time.time()).save(buf, "PNG")
    return Response(buf.getvalue(), mimetype="image/png", headers={"Cache-Control": "no-store"})


def flash_worker(proc, port, serial_number):
    """Reads esptool's output into the flash log; on success waits for the new firmware and remembers the board."""
    for line in proc.stdout:
        line = line.rstrip()
        if not line:
            continue
        with lock:
            flash["log"].append(line)
            pct = flasher.percent(line)
            if pct is not None:
                flash["percent"] = pct
    rc = proc.wait()
    result, error = "", ""
    if rc == 0:
        time.sleep(3.0)                                   # the board boots the new firmware
        info = probe(port)
        if info:
            save_config(port, serial_number)
            with lock:
                conn.update({"tried": [], **found(port, serial_number, info, "flashed, saved")})
            result = f"flashed: {info}"
        else:
            result = "flashed, but the board does not answer yet: press Check"
    else:
        error = f"esptool failed (exit {rc}): see the log"
    with lock:
        flash.update(state="error" if error else "done", result=result, error=error, percent=100 if not error else flash["percent"])


@app.get("/api/flash/ports")
def api_flash_ports():
    """Espressif USB ports the user can pick (never flashed without a pick) and the state of the firmware bundle."""
    saved = load_config().get("serial")
    ok, text, _ = flasher.check_bundle()
    return jsonify(ports=[{"port": p, "serial": s, "saved": bool(saved) and s == saved} for p, s in sorted(espressif_ports().items())],
                   firmware={"ok": ok, "text": text})


@app.post("/api/flash/start")
def api_flash_start():
    d = request.get_json(silent=True) or {}
    port = d.get("port", "")
    ports = espressif_ports()
    if port not in ports:
        return jsonify(error="not an Espressif port"), 400
    ok, text, m = flasher.check_bundle()
    if not ok:
        return jsonify(error=text), 500
    with lock:
        if tx["proc"] is not None or tx["state"] in ("starting", "stopping"):
            return jsonify(error="stop the transmission first"), 409
        if flash["state"] == "flashing":
            return jsonify(error="already flashing"), 409
        flash.update(state="flashing", port=port, percent=0, error="", result="")
        flash["log"].clear()
    camera.stop_previews()
    try:
        proc = flasher.popen(port, m)
    except OSError as e:
        with lock:
            flash.update(state="error", error=str(e))
        return jsonify(error=str(e)), 500
    threading.Thread(target=flash_worker, args=(proc, port, ports[port]), daemon=True).start()
    return jsonify(ok=True)


@app.get("/api/flash/status")
def api_flash_status():
    with lock:
        return jsonify(state=flash["state"], port=flash["port"], percent=flash["percent"], error=flash["error"],
                       result=flash["result"], log=list(flash["log"])[-12:])


@app.get("/api/sounds")
def api_sounds():
    """The music files for still pictures and the remembered choice (random music when there are files, else the test melody)."""
    count = len(sounds.list_sounds())
    choice = load_config().get("picture_sound")
    if choice not in ("random", "melody", "none") or (choice == "random" and not count):
        choice = "random" if count else "melody"
    return jsonify(count=count, choice=choice)


@app.get("/api/pictures")
def api_pictures():
    return jsonify(list_pictures())


@app.get("/api/cameras")
def api_cameras():
    """DirectShow cameras, each with its own microphone (or none: the stream then carries silence)."""
    return jsonify(camera.cameras())


@app.get("/api/audio")
def api_audio():
    """Audio inputs for the camera source, and the remembered choice ("auto" = the camera's own microphone) and delay."""
    cfg = load_config()
    return jsonify(devices=camera.audio_devices(), audio=cfg.get("audio", "auto"))


def saved_delay(cfg, camera_name, audio):
    """(audio delay in ms, saved for exactly this camera + sound source?). Every setup keeps its own delay; before that table
    existed there was one value for all, which is then used until the first Start saves the table."""
    table = cfg.get("audio_delays")
    if isinstance(table, dict):
        value = table.get(f"{camera_name}|{audio}")
        return (value, True) if isinstance(value, int) else (0, False)
    return cfg.get("audio_delay", 0), False


@app.post("/api/audio-delay")
def api_audio_delay_save():
    """Remember the delay for this camera and sound source right away (the slider)."""
    d = request.get_json(silent=True) or {}
    name, audio = str(d.get("camera", "")), str(d.get("audio", ""))
    try:
        delay = int(d["delay"])
    except (KeyError, TypeError, ValueError):
        return jsonify(error="audio delay must be a number"), 400
    if not name or not audio or not -3000 <= delay <= 3000:
        return jsonify(error="camera, sound source and a delay of -3000 to 3000 ms are required"), 400
    table = load_config().get("audio_delays")
    write_config(audio_delays={**(table if isinstance(table, dict) else {}), f"{name}|{audio}": delay})
    return jsonify(ok=True, delay=delay)


@app.get("/api/audio-delay")
def api_audio_delay():
    """The delay remembered for this camera and sound source (the page asks whenever either changes)."""
    delay, saved = saved_delay(load_config(), request.args.get("camera", ""), request.args.get("audio", "auto"))
    return jsonify(delay=delay, saved=saved)


@app.post("/api/camera-test/start")
def api_camera_test_start():
    """Test this PC with the camera, OBS or the clock for the chosen codec, symbol rate and FEC. Nothing goes on air."""
    d = request.get_json(silent=True) or {}
    codec = d.get("codec", "h265")
    source = d.get("source", "camera")
    try:
        sr, fec = int(d["sr"]), d["fec"]
    except (KeyError, TypeError, ValueError):
        return jsonify(error="bad request"), 400
    if codec not in qo100_enc.CODECS or sr not in SYMBOL_RATES or fec not in FECS or source not in ("camera", "obs", "clock", "picture"):
        return jsonify(error="value outside the allowed list"), 400
    chosen = next((c for c in camera.cameras() if c["name"] == d.get("camera")), None) if source == "camera" else None
    if source == "camera" and chosen is None:
        return jsonify(error="unknown camera: reload the camera list"), 400
    if source == "obs" and not obs.connected:
        return jsonify(error="OBS is not connected. Press Start Streaming in OBS first."), 409
    if codec == "h266":
        try:
            qo100_enc.require_vvc()
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
    with lock:
        if tx["proc"] is not None or tx["state"] in ("starting", "stopping"):
            return jsonify(error="stop the transmission first"), 409
        if flash["state"] == "flashing":
            return jsonify(error="the board is being flashed"), 409
    if source == "camera":
        camera.stop_previews()
        time.sleep(0.5)                      # let DirectShow release the camera
    picture_name = d.get("picture", "")
    sound = d.get("sound", "melody")
    if source == "picture":
        if picture_name not in list_pictures():
            return jsonify(error="unknown picture: choose a picture first"), 400
        if sound not in ("random", "melody", "none"):
            return jsonify(error="unknown sound choice"), 400
        if sound == "random" and not sounds.list_sounds():
            sound = "melody"
    import stream_tx
    setup = get_setup()

    def command_for(size, boost=1.0):
        if source == "picture":              # the chosen picture and soundtrack, at exactly this canvas size
            cmd = stream_tx.build("picture", str(PICTURES / picture_name), sr // 1000, fec, setup["callsign"], setup["locator"], 0, 0,
                                  codec=codec, size=size, sound=sound, exact=True)[1]
            return (cmd, sounds.feeder(None, qo100_enc.ffmpeg_path(codec))) if sound == "random" else cmd
        if source == "clock":                # C3CAST draws the clock frames itself: the trial feeds them like a transmission
            import clock_card
            start = time.time() + 0.5
            s, cmd = stream_tx.build("clock", "", sr // 1000, fec, setup["callsign"], setup["locator"], setup["clock_ahead"], start, codec=codec, size=size, boost=boost)
            return cmd, clock_card.frame_feeder(clock_card.ClockRenderer(setup["callsign"], setup["locator"]), start, s["fps"])
        if source == "obs":                  # the relay forwards the OBS picture and sound to this trial's port
            return stream_tx.build("obs", "", sr // 1000, fec, setup["callsign"], setup["locator"], 0, 0, codec=codec,
                                   obs_input=obs.allocate_tx_input(), size=size, boost=boost)[1]
        return stream_tx.build("camera", "", sr // 1000, fec, setup["callsign"], setup["locator"], 0, 0, chosen["name"], "", 0, codec, False,
                               look_of(setup), "", size, boost=boost)[1]
    try:
        camtest.start(codec, sr // 1000, fec, command_for, source,
                      alive=(lambda: obs.connected) if source == "obs" else None,
                      finish=(lambda: obs.forward_to(None)) if source == "obs" else None)
    except ValueError as exc:
        return jsonify(error=str(exc)), 409
    return jsonify(camtest.status())


@app.get("/api/camera-test/status")
def api_camera_test_status():
    return jsonify(camtest.status())


@app.post("/api/camera-test/stop")
def api_camera_test_stop():
    camtest.stop()
    return jsonify(ok=True)


@app.post("/api/camera-test/forget")
def api_camera_test_forget():
    """Go back to the table size for this codec, symbol rate and FEC."""
    d = request.get_json(silent=True) or {}
    try:
        camera_test.forget(d.get("codec", "h265"), int(d["sr"]) // 1000, d["fec"], d.get("source", "camera"))
    except (KeyError, TypeError, ValueError):
        return jsonify(error="bad request"), 400
    return jsonify(ok=True)


def saved_zoom(camera_name):
    """The digital zoom remembered for this camera (1 = none)."""
    table = load_config().get("camera_zooms")
    value = table.get(camera_name) if isinstance(table, dict) else None
    return float(value) if isinstance(value, (int, float)) and camera.ZOOM_MIN <= value <= camera.ZOOM_MAX else 1.0


@app.get("/api/camera-zoom")
def api_camera_zoom():
    return jsonify(zoom=saved_zoom(request.args.get("camera", "")), min=camera.ZOOM_MIN, max=camera.ZOOM_MAX)


@app.post("/api/camera-zoom")
def api_camera_zoom_set():
    """The Zoom slider: remembered for this camera and applied at once to the preview and to a running camera transmission."""
    d = request.get_json(silent=True) or {}
    name = str(d.get("camera", ""))
    try:
        zoom = round(float(d["zoom"]), 2)
    except (KeyError, TypeError, ValueError):
        return jsonify(error="zoom must be a number"), 400
    if not name or not camera.ZOOM_MIN <= zoom <= camera.ZOOM_MAX:
        return jsonify(error=f"a camera and a zoom of {camera.ZOOM_MIN:g} to {camera.ZOOM_MAX:g} are required"), 400
    table = load_config().get("camera_zooms")
    write_config(camera_zooms={**(table if isinstance(table, dict) else {}), name: zoom})
    camera.set_preview_zoom(zoom)
    with lock:
        proc, on_camera = tx["proc"], (tx["settings"] or {}).get("source") == "camera" and (tx["settings"] or {}).get("picture") == name
    if proc is not None and on_camera and proc.stdin:
        try:
            proc.stdin.write(f"zoom {zoom:g}\n")
            proc.stdin.flush()
        except (OSError, ValueError):
            pass
    return jsonify(ok=True, zoom=zoom)


@app.post("/api/obs-listen")
def api_obs_listen():
    """The OBS source is chosen (listen for OBS) or left (stop listening). A running OBS transmission keeps the listener."""
    on = (request.get_json(silent=True) or {}).get("on")
    if not isinstance(on, bool):
        return jsonify(error="on must be true or false"), 400
    with lock:
        busy_obs = (tx["proc"] is not None and (tx["settings"] or {}).get("source") == "obs") or (camtest.running and camtest.state.get("source") == "obs")
    if on:
        obs.start()
    elif not busy_obs:
        obs.stop()
    return jsonify(obs.status())


@app.get("/api/obs-preview")
def api_obs_preview():
    """Live MJPEG picture of what OBS sends (while the listener runs)."""
    if not obs.running:
        abort(409)

    def frames():
        last = 0
        while obs.running:
            count, jpeg = obs.frame()
            if count != last and jpeg:
                last = count
                yield (b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % len(jpeg)) + jpeg + b"\r\n"
            else:
                time.sleep(0.04)
    return Response(stream_with_context(frames()), mimetype="multipart/x-mixed-replace; boundary=frame",
                    headers={"Cache-Control": "no-store"})


@app.get("/api/camera-preview")
def api_camera_preview():
    """Live MJPEG preview of a camera with the overlay. Not while transmitting: the transmission owns the camera then."""
    with lock:
        if tx["proc"] is not None or tx["state"] in ("starting", "stopping") or camtest.running:
            abort(409)
    name = request.args.get("camera", "")
    if name not in [c["name"] for c in camera.cameras()]:
        abort(404)
    return Response(stream_with_context(camera.preview_stream(name, get_setup()["callsign"], look_of(get_setup()), saved_zoom(name))),
                    mimetype="multipart/x-mixed-replace; boundary=frame", headers={"Cache-Control": "no-store"})


@app.get('/api/receivers')
def api_receivers():
    return jsonify(receivers=receivers.status())


@app.post('/api/receivers/<int:number>/start')
def api_receiver_start(number):
    try:
        receivers.start(number)
        return jsonify(ok=True)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400


@app.get("/api/bandplan")
def api_bandplan():
    """QO-100 slot rules (QOCAST's bandplan.py) for the spectrum, the downlink-to-uplink offset and the remembered frequency."""
    return jsonify(offset_mhz=bandplan.DOWNLINK_TO_UPLINK_OFFSET_KHZ / 1000,
                   allowed={str(sr): [k / 1000 for k in bandplan.allowed_slots(sr // 1000)] for sr in SYMBOL_RATES},
                   freq=get_freq(), min=FREQ_MIN, max=FREQ_MAX)


@app.get("/api/size-table")
def api_size_table():
    """The picture sizes for one codec: per symbol rate and FEC the table size, and the size this PC passed in the camera test (if any)."""
    codec, source = request.args.get("codec", "h265"), request.args.get("source", "camera")
    if codec not in qo100_enc.CODECS or source not in ("camera", "obs", "clock", "picture"):
        abort(400)
    rates = sorted({sr for sr, _ in qo100_enc.QO100})
    fecs = list(dict.fromkeys(fec for _, fec in qo100_enc.QO100))
    rows = [{"sr": sr, "cells": [{"fec": fec, "size": qo100_enc.settings(sr, fec, codec=codec)["size"],
                                  "tested": camera_test.remembered(codec, sr, fec, source)} for fec in fecs]} for sr in rates]
    return jsonify(codec=qo100_enc.CODECS[codec], fecs=fecs, rows=rows)


@app.get("/api/plan")
def api_plan():
    try:
        sr, fec, source = int(request.args.get("sr", 0)), request.args.get("fec", ""), request.args.get("source", "picture")
        if sr not in SYMBOL_RATES or fec not in FECS or source not in ("picture", "clock", "camera", "obs"):
            raise ValueError
        name = request.args.get("picture", "")
        picture = str(PICTURES / name) if source == "picture" and name in list_pictures() else None
        codec = request.args.get("codec", "h265")
        tested = camera_test.remembered(codec, sr // 1000, fec, source) if source in ("camera", "obs", "clock", "picture") else None
        boost = camera_test.remembered_boost(codec, sr // 1000, fec, source) if tested else 1.0
        return jsonify({**qo100_enc.plan(sr // 1000, fec, source, codec, picture, tested, boost), "tested": bool(tested), "tested_size": tested})
    except ValueError:
        abort(400)


@app.get("/api/status")
def api_status():
    with lock:
        running = tx["state"] == "transmitting"
        return jsonify(state=tx["state"], error=tx["error"], buffer=tx["buffer"], packets=tx["packets"], cpu_percent=CPU.percent(),
                       elapsed=round(time.time() - tx["t0"]) if running else 0,
                       local=receivers.is_local(), obs=obs.status(), settings=tx["settings"], messages=build_messages(), chart=list(tx["hist"]), events=list(tx["events"]), log=list(tx["log"])[-25:], flashing=flash["state"] == "flashing")


@app.post("/api/mode")
def api_mode():
    """The Satellite | Local switch (Local mode: practise at home, the receivers listen to our own transmitter)."""
    local = (request.get_json(silent=True) or {}).get("local")
    if not isinstance(local, bool):
        return jsonify(error="local must be true or false"), 400
    with lock:
        if tx["proc"] is not None or tx["state"] in ("starting", "stopping"):
            return jsonify(error="stop the transmission first"), 409
    receivers.set_local(local)
    return jsonify(local=local)


@app.post("/api/start")
def api_start():
    d = request.get_json(silent=True) or {}
    source = d.get("source", "picture")
    codec = d.get("codec", "h265")
    if codec not in qo100_enc.CODECS:
        return jsonify(error="unknown video codec"), 400
    if codec == "h266":
        try:
            qo100_enc.require_vvc()
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
    try:
        name, sr, fec, level = d.get("picture", ""), int(d["sr"]), d["fec"], int(d["level"])
    except (KeyError, TypeError, ValueError):
        return jsonify(error="bad request"), 400
    lo, hi = level_limits()
    if not lo <= level <= hi:
        return jsonify(error=f"output level must be {lo} to {hi} (your limits on the Setup page); zero disables transmission"), 400
    if source not in ("picture", "clock", "camera", "obs"):
        return jsonify(error="unknown source"), 400
    if not setup_ready():
        return jsonify(error="set your callsign and locator on the Setup page first"), 400
    if source == "picture" and name not in list_pictures():
        return jsonify(error="unknown picture"), 400
    sound = d.get("sound", "melody")
    if sound not in ("random", "melody", "none"):
        return jsonify(error="unknown sound choice"), 400
    if sound == "random" and not sounds.list_sounds():
        sound = "melody"                                # no music files (any more): the test melody
    if source == "picture":
        write_config(picture_sound=sound)
    camera_name = mic = ""
    delay = 0
    separate_audio = False
    if source == "camera":
        chosen = next((c for c in camera.cameras() if c["name"] == d.get("camera")), None)
        if chosen is None:
            return jsonify(error="unknown camera: reload the camera list"), 400
        camera_name, mic = chosen["name"], chosen["mic"] or ""
        choice = d.get("audio", "auto")
        if choice == "none":
            mic = ""
        elif choice != "auto":
            if choice not in camera.audio_devices():
                return jsonify(error="unknown audio device: reload the list"), 400
            mic = choice
        separate_audio = camera.uses_separate_audio(chosen["mic"], mic)
        try:
            delay = int(d.get("delay", 0))
        except (TypeError, ValueError):
            return jsonify(error="audio delay must be a number"), 400
        if not -3000 <= delay <= 3000:
            return jsonify(error="audio delay: -3000 to 3000 ms"), 400
        table = load_config().get("audio_delays")
        write_config(audio=choice, audio_delay=delay,
                     audio_delays={**(table if isinstance(table, dict) else {}), f"{chosen['name']}|{choice}": delay})
    if source == "obs" and not obs.connected:
        return jsonify(error="OBS is not connected. Press Start Streaming in OBS first."), 409
    camera.stop_previews()                  # a preview holds the camera; the transmission needs it
    if source == "camera":
        time.sleep(0.5)                     # let DirectShow release it
    if sr not in SYMBOL_RATES or fec not in FECS:
        return jsonify(error="value outside the allowed list"), 400
    freq, freq_error = check_freq(d.get("freq", get_freq()), sr)
    if freq_error:
        return jsonify(error=freq_error), 400
    if camtest.running:
        return jsonify(error="the camera test is running: wait or stop it first"), 409
    with lock:
        if tx["proc"] is not None or tx["state"] in ("starting", "stopping"):
            return jsonify(error="already transmitting"), 409
        if flash["state"] == "flashing":
            return jsonify(error="the board is being flashed"), 409
        if not conn["connected"]:
            return jsonify(error="board not connected: run the connection check first"), 409
        port = conn["port"]
        tx.update(state="starting", error="", buffer="", packets="", stopping=False,
                  stream="", buf_lo=None, pad=0.0, pad_bad=0, underruns=0, pk=None, end=None, lag=(0.0, 0.0), under_seen=0)
        tx["hist"].clear(); tx["events"].clear(); tx["flags"].clear()
        tx["log"].clear()
        tx["settings"] = {"source": source, "picture": {"picture": name, "clock": "SBB clock", "camera": camera_name, "obs": "OBS"}[source],
                          "sr": sr, "fec": fec, "level": level, "freq": freq, "codec": codec}
    try:
        setup = get_setup()
        tested = camera_test.remembered(codec, sr // 1000, fec, source) if source in ("camera", "obs", "clock", "picture") else None
        obs_input = obs.allocate_tx_input() if source == "obs" else ""   # the relay forwards to this transmission from now on
        cmd = [*paths.worker_cmd("stream_tx"), "--source", source, "--codec", codec,
               "--picture", str(PICTURES / name) if source == "picture" else "",
               *(["--sound", sound, "--sounds", str(sounds.SOUNDS)] if source == "picture" else []),
               "--camera", camera_name, "--mic", mic, *(["--zoom", f"{saved_zoom(camera_name):g}"] if source == "camera" else []), *(["--size", tested, "--boost", f"{camera_test.remembered_boost(codec, sr // 1000, fec, source):g}"] if tested else []), "--delay", str(delay), *(["--separate-audio"] if separate_audio else []), *([] if setup["marquee"] else ["--no-marquee"]),
               *([] if setup["banner"] else ["--no-banner"]), *(["--local-time"] if setup["local_time"] else []),
               "--port", port, "--freq", freq, "--baud", str(sr), "--fec", fec, "--amp", str(level),
               *(["--obs-input", obs_input] if obs_input else []), "--seconds", str(MAX_SECONDS), "--callsign", setup["callsign"], "--locator", setup["locator"],
               "--ahead", str(setup["clock_ahead"])]
        flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
        debug.log("TX", f"start: {source} {codec} {freq} MHz {sr // 1000} kS/s FEC {fec} level {level} on {port}" + (" (Local mode)" if receivers.is_local() else ""))
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                encoding="utf-8", errors="replace", creationflags=flags)
    except Exception as e:
        obs.forward_to(None)
        with lock:
            tx.update(state="error", error=str(e))
        return jsonify(error=str(e)), 500
    previous = last_settings()                           # remembered for next time: the page opens with these settings
    write_config(freq=freq, last={**previous, "source": source, "sr": sr, "fec": fec, "codec": codec, "level": level,
                                  **({"picture": name} if source == "picture" else {}), **({"camera": camera_name} if source == "camera" else {})})
    with lock:
        tx["proc"] = proc
    threading.Thread(target=reader, args=(proc,), daemon=True).start()
    return jsonify(ok=True)


@app.post("/api/stop")
def api_stop():
    return jsonify(ok=stop_tx())


@app.route("/favicon.ico")
def favicon():
    return send_from_directory(app.static_folder, "c3cast.ico")


@app.post("/api/quit")
def api_quit():
    """The END button: stop any transmission, then shut the server down (after this reply has been sent)."""
    stop_tx()
    if SERVER:
        threading.Timer(0.5, SERVER[0].shutdown).start()
    return jsonify(ok=True)


SERVER = []        # the running server, for /api/quit
WATCH = {"seen": time.time(), "bye": 0.0}
BYE_GRACE = 10          # s after the page said goodbye, with no page request since: quit
SILENT_LIMIT = 180      # s without any request: quit (hidden tabs are throttled to about one request a minute)
FIRST_PAGE_LIMIT = 120  # s to wait at startup for the first page


def watch_pages():
    """Quit (and stop any transmission) when no page is left: closed tab, crashed browser, sleeping PC. Never at startup before the
    first page has had time to open. C3CAST_NO_AUTOQUIT=1 turns it off."""
    started = time.time()
    first_seen = False
    while True:
        time.sleep(1)
        now = time.time()
        first_seen = first_seen or WATCH["seen"] > started + 0.5
        closed = WATCH["bye"] and now - WATCH["bye"] > BYE_GRACE and WATCH["seen"] < WATCH["bye"]
        silent = now - WATCH["seen"] > (SILENT_LIMIT if first_seen else FIRST_PAGE_LIMIT)
        if closed or silent:
            print(flush=True)
            print("  browser page closed: stopping" if closed else "  no browser page any more: stopping", flush=True)
            stop_tx()
            if SERVER:
                SERVER[0].shutdown()
            return


def free_port(first):
    """The first free local port from `first` on (a second C3CAST, or another program, may hold 5000)."""
    import socket
    for port in range(first, first + 20):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise SystemExit(f"no free local port from {first} on")


WELCOME = """
  ============================================================
    {name} v{version}   -   the 5 EUR DATV modulator
    Plug. Flash. Play.                          by HB9IIU
  ============================================================

    Welcome, and thank you for trying C3CAST!

    Your browser opens at   {url}
    (if it does not, copy that address into your browser)

    Keep this window open while you use C3CAST;
    close it to quit.

    Licensed radio amateurs only. Use a filter before any
    amplifier. Firmware: ESP32-DATV by SP8ESA.

    73 de HB9IIU
  ============================================================
"""


def serve():
    from single_instance import MainInstance
    with MainInstance() as instance:
        if not instance.acquired:
            url = instance.existing_url()
            print('C3CAST is already running. Use its existing browser window.' + (f'  {url}' if url else ''), flush=True)
            if url and not os.environ.get('C3CAST_NO_BROWSER'):
                import urllib.request
                try:
                    with urllib.request.urlopen(url + '/api/window/state', timeout=1) as response:
                        occupied = json.load(response).get('occupied', True)
                    if not occupied:
                        import webbrowser
                        webbrowser.open(url)
                except (OSError, ValueError):
                    pass
            return
        _serve(instance)


def _serve(instance):
    """Run the web app. It opens the browser (C3CAST_NO_BROWSER=1 stops that; C3CAST_PORT sets the first port).
    The server is started directly (not through app.run), so Flask's and Werkzeug's development-server banner, with its red
    warning, and the line per request stay out of the console: only the welcome note and real errors show."""
    import logging
    from werkzeug.serving import make_server
    app.config['SINGLE_WINDOW'] = True
    PICTURES.mkdir(parents=True, exist_ok=True)
    threading.Thread(target=qo100_enc.video_encoder, daemon=True).start()     # GPU or software: decided once, silently
    port = free_port(int(os.environ.get("C3CAST_PORT", "5000")))
    url = f"http://127.0.0.1:{port}"
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    server = make_server("127.0.0.1", port, app, threaded=True)
    SERVER.append(server)
    instance.publish(url)
    if not os.environ.get("C3CAST_NO_AUTOQUIT"):
        threading.Thread(target=watch_pages, daemon=True).start()
    print(WELCOME.format(name=version.APP_NAME, version=version.__version__, url=url), flush=True)
    debug.log("APP", f"{version.APP_NAME} {version.__version__} on {url}; debug output on")
    threading.Thread(target=tuner_assignment.slots, daemon=True).start()     # search now, so the page need not wait
    if not os.environ.get("C3CAST_NO_BROWSER"):
        import webbrowser
        threading.Timer(1.2, webbrowser.open, [url]).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        stop_tx()
    finally:
        stop_tx()
        receivers.stop()
        server.server_close()
    print(flush=True)
    print("  73 de HB9IIU", flush=True)
    print(flush=True)


if __name__ == "__main__":
    serve()
