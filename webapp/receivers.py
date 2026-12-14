"""Own the two browser receivers; never attach to another application's local services."""
import atexit
import json
import os
import socket
import subprocess
import threading
import time
import urllib.request

import debug
import paths
import tuner_assignment
import tuner_access

_lock = threading.RLock()
_workers = {}
_closing = False
_local = False                  # Local mode: never remembered, C3CAST always starts in Satellite mode


def _port(kind=socket.SOCK_STREAM):
    with socket.socket(socket.AF_INET, kind) as sock:
        if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def is_local():
    return _local


def set_local(value):
    """Local mode: the receivers listen to our own uplink. They are stopped here and the page starts them again."""
    global _local
    with _lock:                                     # held while they stop, so none starts before the tuner is free
        if value == _local:
            return
        _local = value
        debug.log('MODE', ('Local' if value else 'Satellite') + ': stopping the receivers')
        processes = [entry['proc'] for entry in _workers.values() if entry.get('proc')]
        for entry in _workers.values():
            entry['cancelled'] = True
        _workers.clear()
        _end(processes)


def status():
    slots = tuner_assignment.slots()
    with _lock:
        for entry in _workers.values():
            if entry['state'] == 'running' and entry['proc'].poll() is not None:
                entry.update(state='error', error='Receiver stopped unexpectedly; click a spectrum signal to restart')
        return [dict(number=n, label=slots[n-1]['label'] if len(slots) >= n else 'No receiver connected',
                     connected=len(slots) >= n, available=len(slots) >= n and _workers.get(n, {}).get('state') != 'unavailable', state=_workers.get(n, {}).get('state', 'stopped'),
                     error=_workers.get(n, {}).get('error', ''),
                     url=_workers.get(n, {}).get('url')) for n in (1, 2)]


def start(number):
    """Launch asynchronously; the page polls readiness without holding up transmission requests."""
    global _closing
    if number not in (1, 2):
        raise ValueError('Receiver must be 1 or 2')
    with _lock:
        if _closing:
            raise ValueError('C3CAST is closing')
        entry = _workers.get(number)
        if entry and entry['state'] in ('starting', 'running'):
            if entry['state'] == 'starting' or entry.get('proc') and entry['proc'].poll() is None:
                return
        slot = tuner_assignment.slot_for(number)
        if not slot:
            raise ValueError('No receiver connected')
        # Pico channel 2 belongs to the first receiver's hardware service.
        first = tuner_assignment.slot_for(1)
        shared = (number == 2 and first and slot['channel'] == 2 and slot['tuner'] == first['tuner']
                  and slot['tuner'] in ('picotuner', 'picotuner_eth', 'minitiouner')
                  and slot.get('serial') == first.get('serial'))
        if shared:
            start(1)
        entry = dict(state='starting', error='', port=_port(), service_port=_port(), ts_port=_port(socket.SOCK_DGRAM), ts_port2=_port(socket.SOCK_DGRAM))
        if shared:
            entry['service_port'] = _workers[1]['service_port']
            entry['ts_port'] = _workers[1]['ts_port2']
            entry['primary_port'] = _workers[1]['port']
        entry['url'] = f"http://127.0.0.1:{entry['port']}"
        _workers[number] = entry
        debug.log('RX', f"receiver {number}: starting on {slot['label']}" + (' (shares receiver 1\'s tuner service)' if shared else ''))
        threading.Thread(target=_launch, args=(number, slot, entry, shared), daemon=True).start()


def _launch(number, slot, entry, shared):
    started = time.perf_counter()
    try:
        if not shared:
            access = tuner_access.check(slot)
            debug.log('RX', f"receiver {number}: tuner access check {'ok' if access else 'not possible'} ({debug.ms(started)})")
        else:
            deadline = time.monotonic() + 25
            primary = _workers.get(1) or {'state': 'stopped'}
            while primary['state'] == 'starting' and time.monotonic() < deadline and not _closing:
                time.sleep(.1)
            if primary['state'] == 'unavailable':
                raise tuner_access.AccessError(primary['error'])
            if primary['state'] != 'running':
                raise ValueError(primary.get('error') or 'The primary PicoTuner receiver did not start')
        data = paths.RECEIVER_DATA / str(number)
        data.mkdir(parents=True, exist_ok=True)
        ffmpeg = paths.TOOLS / 'ffmpeg' / 'bin' / 'ffmpeg.exe'      # the one ffmpeg C3CAST ships: it transmits and it re-encodes the received picture for the browser
        if not ffmpeg.is_file():
            raise ValueError('ffmpeg is missing (tools/ffmpeg/bin); see docs/RECEIVERS.md')
        command = paths.worker_cmd('receiver') + [
            '--no-browser', '--watch-stdin', '--port', str(entry['port']),
            '--service-port', str(entry['service_port']), '--ts-port', str(entry['ts_port']),
            '--ts-port2', str(entry['ts_port2']),
            '--settings', str(data / 'settings.json'), '--logs', str(data / 'logs'),
            '--ffmpeg', str(ffmpeg), '--ffmpeg-av1', str(ffmpeg),            # the same ffmpeg decodes AV1 (libdav1d)
            '--tuner', slot['tuner'], '--label', slot['label']]
        if shared:
            command += ['--channel', '2', '--primary-port', str(entry['primary_port'])]
        if _local:
            command += ['--local']
        env = dict(os.environ)
        if slot['serial']:
            env['QOCAST_TUNER_SERIAL'] = slot['serial']
        else:
            env.pop('QOCAST_TUNER_SERIAL', None)
        with _lock:
            if _closing or entry.get('cancelled'):       # closing, or the mode changed meanwhile
                return
            log = (data / 'server.log').open('wb')
            try:
                proc = subprocess.Popen(command, cwd=paths.RECEIVER, env=env, stdin=subprocess.PIPE,
                                        stdout=log, stderr=log,
                                        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            finally:
                log.close()
            entry['proc'] = proc
        debug.log('RX', f"receiver {number}: process {proc.pid} on port {entry['port']}" + (', Local mode' if '--local' in command else '') + f", log {data / 'server.log'}")
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and proc.poll() is None and not _closing:
            try:
                with urllib.request.urlopen(entry['url'] + '/devices', timeout=.5) as response:
                    json.load(response)
                entry['state'] = 'running'
                debug.log('RX', f'receiver {number}: ready after {debug.ms(started)}')
                return
            except (OSError, ValueError):
                time.sleep(.2)
        raise ValueError('Receiver did not start; check receivers/' + str(number) + '/server.log')
    except (OSError, ValueError) as error:
        debug.log('RX', f'receiver {number}: failed after {debug.ms(started)}: {error}')
        entry.update(state='unavailable' if isinstance(error, tuner_access.AccessError) else 'error', error=str(error))
        proc = entry.get('proc')
        if proc and proc.poll() is None:
            proc.stdin.close()


def stop():
    global _closing
    with _lock:
        _closing = True
        processes = [entry['proc'] for entry in _workers.values() if entry.get('proc')]
    _end(processes)


def _end(processes):
    # EOF asks the servers to clean up their demodulator and encoder before exiting.
    for proc in processes:
        if proc.poll() is None:
            try:
                proc.stdin.close()
            except OSError:
                pass
    for proc in processes:
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.terminate()
            proc.wait(timeout=5)


atexit.register(stop)
