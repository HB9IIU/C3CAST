"""Receiver ownership, assignment and browser embedding without opening USB hardware."""
import sys
import unittest
import threading
import time
from pathlib import Path
from unittest.mock import patch, MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'webapp'))
import app as web
import receivers
import tuner_assignment
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'webapp' / 'receiver'))
from tuners import QocastBackend, UdpSource
import usb_devices


class Receivers(unittest.TestCase):
    def test_pro_two_ftdi_interfaces_are_one_tuner_with_two_channels(self):
        devices = [(b'DA1SHPCEA', b'MiniTiouner_Pro_TS1 A'),
                   (b'DA1SHPCEB', b'MiniTiouner_Pro_TS1 B'),
                   (b'DA5VYFA9A', b'MiniTiouner_Pro_TS2 A'),
                   (b'DA5VYFA9B', b'MiniTiouner_Pro_TS2 B')]

        class Driver:
            def FT_CreateDeviceInfoList(self, count):
                count._obj.value = len(devices)
                return 0

            def FT_GetDeviceInfoList(self, nodes, count):
                for node, (serial, description) in zip(nodes, devices):
                    node.SerialNumber, node.Description = serial, description
                return 0

        instances = [r'USB\VID_0403&PID_6010\DA1SHPCE', r'USB\VID_0403&PID_6010\DA5VYFA9']
        def product(cfg, instance, kind):
            return 'MiniTiouner_Pro_TS1' if instance.endswith('DA1SHPCE') else 'MiniTiouner_Pro_TS2'

        with patch.object(tuner_assignment.ctypes, 'WinDLL', return_value=Driver(), create=True), \
             patch.object(usb_devices, '_manager', return_value=None), \
             patch.object(usb_devices, '_instance_ids', return_value=instances), \
             patch.object(usb_devices, '_text', side_effect=product), \
             patch.object(tuner_assignment.pico_network, 'found', return_value=[]):
            self.assertEqual(usb_devices.detect()[0]['count'], 1)
            slots = tuner_assignment._enumerate()
        self.assertEqual([(s['channel'], s['serial']) for s in slots],
                         [(1, 'DA5VYFA9'), (2, 'DA5VYFA9')])

    def test_unlocked_udp_wait_is_cancelled_promptly(self):
        source = UdpSource(0, first_timeout=30)
        result = []
        worker = threading.Thread(target=lambda: result.append(source.read1(4096)))
        worker.start()
        time.sleep(.05)
        source.close()
        worker.join(timeout=1)
        self.assertFalse(worker.is_alive(), 'a cancelled tuner wait must not block a new selection')
        self.assertEqual(result, [b''])

    def test_absent_hardware_and_invalid_number(self):
        with patch.object(tuner_assignment, 'slots', return_value=[]):
            client = web.app.test_client()
            self.assertFalse(any(r['available'] for r in client.get('/api/receivers').json['receivers']))
            self.assertEqual(client.post('/api/receivers/1/start', json={}).status_code, 400)
            self.assertEqual(client.post('/api/receivers/3/start', json={}).status_code, 400)

    def test_pico_second_channel_shares_service_and_correct_udp_port(self):
        slots = [dict(tuner='picotuner', channel=n, serial=None, label=f'Pico {n}') for n in (1, 2)]
        with patch.object(receivers, '_workers', {}), patch.object(receivers, '_closing', False), \
             patch.object(tuner_assignment, 'slots', return_value=slots), \
             patch.object(receivers.threading, 'Thread'):
            receivers.start(2)
            first, second = receivers._workers[1], receivers._workers[2]
            self.assertEqual(second['service_port'], first['service_port'])
            self.assertEqual(second['ts_port'], first['ts_port2'])
            self.assertNotEqual(first['port'], second['port'])
            self.assertNotEqual(first['ts_port'], second['ts_port'])

    def test_serial_pinning_and_worker_arguments(self):
        slot = dict(tuner='minitiouner', channel=1, serial='TEST123', label='MiniTiouner TEST123')
        entry = dict(port=19000, service_port=19001, ts_port=19002, ts_port2=19003, url='http://127.0.0.1:19000')
        proc = MagicMock()
        proc.poll.return_value = None
        import tempfile
        with tempfile.TemporaryDirectory() as tmp, patch.object(receivers, '_closing', False), \
             patch.object(receivers.tuner_access, 'check', return_value=True), \
             patch.object(receivers.paths, 'RECEIVER_DATA', Path(tmp)), \
             patch.object(receivers.paths, 'RECEIVER', Path(tmp)), \
             patch.object(receivers.subprocess, 'Popen', return_value=proc) as popen, \
             patch.object(receivers.urllib.request, 'urlopen') as open_url:
            (Path(tmp) / 'bin').mkdir()
            (Path(tmp) / 'bin' / 'ffmpeg.exe').touch()
            open_url.return_value.__enter__.return_value.read.return_value = b'{}'
            for number in (1, 2):
                with self.subTest(receiver=number):
                    receivers._launch(number, slot, entry, False)
                    self.assertEqual(entry['state'], 'running')
                    command = popen.call_args.args[0]
                    self.assertIn('--watch-stdin', command)
                    self.assertNotIn('--no-autotune', command)  # Both receivers start on the beacon.
                    self.assertEqual(popen.call_args.kwargs['env']['QOCAST_TUNER_SERIAL'], 'TEST123')

    def test_stop_closes_parent_pipe_and_waits(self):
        proc = MagicMock()
        proc.poll.return_value = None
        with patch.object(receivers, '_workers', {1: {'proc': proc}}), patch.object(receivers, '_closing', False):
            receivers.stop()
            proc.stdin.close.assert_called_once()
            proc.wait.assert_called_once()
            proc.terminate.assert_not_called()

    def test_pico_channel_two_can_prepare_primary_without_tuning_rx_one(self):
        backend = QocastBackend('picotuner', None, 19001, 19002, 9750, 0, 'off', 'A',
                                Path('.'), channel=2, primary_port=19000)
        with patch.object(backend, 'api', side_effect=ConnectionError('not started')), \
             patch('tuners.urllib.request.urlopen') as open_url:
            backend.ensure_service()
        request = open_url.call_args.args[0]
        self.assertEqual(request.full_url, 'http://127.0.0.1:19000/prepare')
        self.assertEqual(request.get_header('Origin'), 'http://127.0.0.1:19000')
        self.assertIsNone(backend.service)

    def test_busy_tuner_reports_ownership_conflict_without_waiting_for_timeout(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / 'service.exe'
            exe.touch()
            backend = QocastBackend('minitiouner', exe, 19001, 19002, 9750, 0, 'off', 'A', Path(tmp))
            process = MagicMock(returncode=2)
            process.poll.return_value = 2
            with patch.object(backend, 'api', side_effect=ConnectionError('not started')), \
                 patch('tuners.subprocess.Popen', return_value=process), patch('tuners.time.sleep') as sleep:
                with self.assertRaisesRegex(ValueError, 'Another player or tuner service'):
                    backend.ensure_service()
                sleep.assert_not_called()

    def slots_for(self, free, plugged, pico=False, readable=True):
        devices = [dict(id='minitiouner', count=plugged, label='MiniTiouner')] if plugged else []
        if pico:
            devices.append(dict(id='picotuner', count=1, label='PicoTuner', usb_ids=[[1, 2]]))
        with patch.object(usb_devices, 'detect', return_value=devices), \
             patch.object(tuner_assignment, 'free_tuners', return_value=free), \
             patch.object(tuner_assignment, '_pro2_serials', return_value=set()), \
             patch.object(tuner_assignment.pico_network, 'found', return_value=[]), \
             patch.object(tuner_assignment, '_driver_readable', return_value=readable):
            return [(s['tuner'], s['channel'], s['serial']) for s in tuner_assignment._enumerate()]

    def test_network_pico_and_pro2_share_receiver_service(self):
        for tuner, serial in (('picotuner_eth', '192.168.0.9-9900'), ('minitiouner', 'PRO123')):
            slots = [dict(tuner=tuner, channel=n, serial=serial, label=f'{tuner} {n}') for n in (1, 2)]
            with self.subTest(tuner=tuner), patch.object(receivers, '_workers', {}), \
                 patch.object(receivers, '_closing', False), patch.object(tuner_assignment, 'slots', return_value=slots), \
                 patch.object(receivers.threading, 'Thread'):
                receivers.start(2)
                self.assertEqual(receivers._workers[2]['service_port'], receivers._workers[1]['service_port'])
                self.assertEqual(receivers._workers[2]['ts_port'], receivers._workers[1]['ts_port2'])

    def test_network_and_pro2_assignment(self):
        devices = [dict(id='minitiouner', count=1, label='MiniTiouner')]
        with patch.object(usb_devices, 'detect', return_value=devices), \
             patch.object(tuner_assignment, 'free_tuners', return_value=['PRO123']), \
             patch.object(tuner_assignment, '_pro2_serials', return_value={'PRO123'}), \
             patch.object(tuner_assignment.pico_network, 'found', return_value=[{'address': '192.168.0.9', 'port': 9900}]):
            slots = tuner_assignment._enumerate()
        self.assertEqual([(s['tuner'], s['channel']) for s in slots],
                         [('minitiouner', 1), ('minitiouner', 2), ('picotuner_eth', 1), ('picotuner_eth', 2)])

    def test_a_minitiouner_held_by_another_program_is_left_out(self):
        # plugged in but another program holds it: it shows no name, so the PicoTuner gets receivers 1 and 2 (like QOCAST)
        self.assertEqual(self.slots_for([], 1, pico=True), [('picotuner', 1, None), ('picotuner', 2, None)])

    def test_a_free_minitiouner_comes_first(self):
        self.assertEqual(self.slots_for(['DA582LER'], 1, pico=True),
                         [('minitiouner', 1, 'DA582LER'), ('picotuner', 1, None), ('picotuner', 2, None)])

    def test_only_the_free_one_of_two_minitiouners_is_listed(self):
        self.assertEqual(self.slots_for(['SECOND'], 2), [('minitiouner', 1, 'SECOND')])

    def test_driver_not_readable_keeps_the_plugged_ones_without_serial(self):
        self.assertEqual(self.slots_for([], 1, readable=False), [('minitiouner', 1, None)])

    def test_actual_page_places_both_receivers_before_telemetry(self):
        with patch.object(web, 'load_config', return_value={}):
            page = web.app.test_client().get('/').text
        self.assertIn('data-receiver="1"', page)
        self.assertIn('data-receiver="2"', page)
        self.assertLess(page.index('id="receivers"'), page.index('>Telemetry<'))
        self.assertIn('id="rxTargetLabel"', page)
        self.assertEqual(page.count('class="rx-pill"'), 2)
        self.assertNotIn('rx-tuning', page)
        self.assertEqual(page.count('class="rx-eye-display"'), 2)


if __name__ == '__main__':
    unittest.main()
