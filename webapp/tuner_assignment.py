"""Which receiver (web player 1, 2) gets which tuner Automatic: nobody chooses.

When QOCAST starts, every tuner that is plugged in is listed, in this order: the MiniTiouners (one each, by serial
number), a PicoTuner (two: channel 1 and channel 2), then the RTL-SDR. Receiver 1 takes the first, receiver 2 the
second. The list is made once and kept until QOCAST ends (a running receiver holds its tuner, which hides it from
the listing); while nothing was found yet it is made again at the next look.

Only a listing of the USB devices is read: nothing is opened.
"""

import ctypes
import sys
import threading
import time
from ctypes import wintypes
import debug
import pico_network

from paths import RECEIVER as WEBPLAYER_DIR

NAMES = ("MiniTiouner", "NIM tuner")
_slots = []
_lock = threading.Lock()
_reported = None                # what the last debug report said: with no tuner, the search repeats at every look


class _Node(ctypes.Structure):
    _fields_ = [("Flags", wintypes.DWORD), ("Type", wintypes.DWORD), ("ID", wintypes.DWORD), ("LocId", wintypes.DWORD),
                ("SerialNumber", ctypes.c_char * 16), ("Description", ctypes.c_char * 64), ("ftHandle", ctypes.c_void_p)]


def free_tuners():
    """Serials of the free MiniTiouners that show a name (without the port letter: "DA582LERA" is the A port of
    "DA582LER"), sorted. A MiniTiouner another program holds shows no name, so it is not in this list; [] if the driver
    cannot be read."""
    try:
        library = ctypes.WinDLL("ftd2xx.dll")
    except OSError:
        return []
    count = wintypes.DWORD(0)
    if library.FT_CreateDeviceInfoList(ctypes.byref(count)) != 0 or not count.value:
        return []
    nodes = (_Node * count.value)()
    if library.FT_GetDeviceInfoList(nodes, ctypes.byref(count)) != 0:
        return []
    found = set()
    for node in nodes[:count.value]:
        description = node.Description.decode(errors="replace")
        serial = node.SerialNumber.decode(errors="replace")
        if description.startswith(NAMES) and "_Pro_TS1" not in description and description.rstrip().endswith(" A") and serial:
            found.add(serial[:-1])
    return sorted(found)


def _enumerate():
    """The tuners that are plugged in AND free, as QOCAST does: a MiniTiouner another program holds is left out and the
    next tuner takes its place (so with a PicoTuner: receiver 1 = channel 1, receiver 2 = channel 2)."""
    if str(WEBPLAYER_DIR) not in sys.path:
        sys.path.insert(0, str(WEBPLAYER_DIR))
    import usb_devices
    step = time.perf_counter()
    devices = usb_devices.detect()
    usb_time = debug.ms(step)
    found = {entry["id"]: entry["count"] for entry in devices}
    result = []
    step = time.perf_counter()
    serials = free_tuners()
    pro2 = _pro2_serials()
    ftdi_time = debug.ms(step)
    plugged = found.get("minitiouner", 0)
    usable = [None] * plugged if not serials and not _driver_readable() else serials[:plugged]
    for serial in usable:
        result.append(dict(tuner="minitiouner", channel=1, serial=serial,
                           label="MiniTiouner" + (f" {serial}" if serial else "")))
        if serial in pro2:
            result.append(dict(tuner="minitiouner", channel=2, serial=serial, label=f"MiniTiouner {serial} channel 2"))
    if "picotuner" in found:
        pico_ids = next((entry.get("usb_ids", []) for entry in devices if entry["id"] == "picotuner"), [])
        result += [dict(tuner="picotuner", channel=1, serial=None, label="PicoTuner channel 1", usb_ids=pico_ids),
                   dict(tuner="picotuner", channel=2, serial=None, label="PicoTuner channel 2", usb_ids=pico_ids)]
    step = time.perf_counter()
    network = pico_network.found()
    network_time = debug.ms(step)
    for device in network:
        for channel in (1, 2):
            result.append(dict(tuner="picotuner_eth", channel=channel, serial=f"{device['address']}-{device['port']}",
                               label=f"PicoTuner {device['address']} channel {channel}"))
    if "rtlsdr" in found:
        result.append(dict(tuner="rtlsdr", channel=1, serial=None, label="RTL-SDR"))
    try:
        _report(devices, serials, pro2, network, result, (usb_time, ftdi_time, network_time))
    except Exception as error:          # a debug report must never stop discovery
        debug.log("TUNER", f"report failed: {error!r}")
    return result


def _report(devices, serials, pro2, network, result, times):
    """Debug: everything discovery saw, printed again only when it changes."""
    global _reported
    if not debug.DEBUG:
        return
    seen = repr((devices, serials, sorted(pro2), network, result, _ftdi_nodes()))
    if seen == _reported:
        return
    _reported = seen
    debug.log("TUNER", f"USB listing ({times[0]}): " + ("nothing that is a receiver" if not devices else ""))
    for d in devices:
        debug.log("TUNER", f"    {d['id']} x {d['count']}  \"{d['label']}\"  serials {d.get('serials') or '-'}  usb ids {d.get('usb_ids') or '-'}")
    nodes = _ftdi_nodes()
    debug.log("TUNER", f"FTDI driver ({times[1]}): " + (f"{len(nodes)} port(s)" if nodes else "no ports, or driver not readable"))
    for serial, description, flags in nodes:
        debug.log("TUNER", f"    serial {serial or '(hidden)':<10} \"{description}\"" + ("  IN USE by a program" if flags & 1 else "  free"))
    debug.log("TUNER", f"free MiniTiouners: {serials or 'none'}" + (f"  (two tuners on: {sorted(pro2)})" if pro2 else ""))
    debug.log("TUNER", f"network PicoTuner ({times[2]}): " + (", ".join(f"{n.get('serial', '?')} at {n.get('address')}:{n.get('port')}" for n in network) or "none heard"))
    debug.log("TUNER", f"result: {len(result)} receiver tuner(s)")
    for number, slot in enumerate(result, 1):
        debug.log("TUNER", f"    {number}: {slot['label']}  (type {slot['tuner']}, channel {slot['channel']})" + ("" if number <= 2 else "  not used"))


def _ftdi_nodes():
    """[(serial, description, flags)] as the FTDI driver lists them; flag 1 = opened by a program."""
    try:
        library = ctypes.WinDLL("ftd2xx.dll")
        count = wintypes.DWORD(0)
        if library.FT_CreateDeviceInfoList(ctypes.byref(count)) != 0 or not count.value:
            return []
        nodes = (_Node * count.value)()
        if library.FT_GetDeviceInfoList(nodes, ctypes.byref(count)) != 0:
            return []
        return [(n.SerialNumber.decode(errors="replace"), n.Description.decode(errors="replace"), n.Flags) for n in nodes[:count.value]]
    except (OSError, AttributeError):
        return []


def _pro2_serials():
    try:
        library = ctypes.WinDLL('ftd2xx.dll')
        count = wintypes.DWORD(0)
        if library.FT_CreateDeviceInfoList(ctypes.byref(count)) != 0 or not count.value:
            return set()
        nodes = (_Node * count.value)()
        if library.FT_GetDeviceInfoList(nodes, ctypes.byref(count)) != 0:
            return set()
        devices = [(n.SerialNumber.decode(errors='replace'), n.Description.decode(errors='replace')) for n in nodes[:count.value]]
        if not any('_Pro_TS1' in description for _, description in devices):
            return set()
        return {serial[:-1] for serial, description in devices if serial and description.startswith('MiniTiouner_Pro_TS2 A')}
    except (OSError, AttributeError):
        return set()


def _driver_readable():
    """True if the FTDI driver can be read at all (then an empty list means: every MiniTiouner is held by another program)."""
    try:
        library = ctypes.WinDLL("ftd2xx.dll")
    except OSError:
        return False
    return library.FT_CreateDeviceInfoList(ctypes.byref(wintypes.DWORD(0))) == 0


def slots():
    """[{tuner, channel, serial, label}, ...]: slot 0 is receiver 1's tuner, slot 1 receiver 2's."""
    global _slots
    with _lock:                                 # the search at launch and the page's first question must not both run it
        if not _slots:
            started, first = time.perf_counter(), _reported is None
            try:
                _slots = _enumerate()
            except (OSError, ImportError, AttributeError) as error:
                debug.log("TUNER", f"discovery failed: {error!r}")
                _slots = []
            if first:
                debug.log("TUNER", f"discovery done in {debug.ms(started)}")
        return _slots


def slot_for(number):
    """The tuner receiver ``number`` gets, or None."""
    found = slots()
    return found[number - 1] if len(found) >= number else None
