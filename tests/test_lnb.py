"""LNB offset: the receiver status carries the carrier offset, and a changed oscillator reaches the tuner service."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'webapp' / 'receiver'))
from rx_status import ReceiverStatus
from tuners import QocastBackend


def backend(channel=1):
    return QocastBackend('minitiouner', None, 1, 2, 9750.0, 0.0, 'off', 'A', Path('.'), channel)


class Lnb(unittest.TestCase):
    def test_carrier_offset_is_reported_while_locked_only(self):
        status = ReceiverStatus()
        status.set_running(True)
        status.set_hardware(True, 'DVB-S2 QPSK 1/2', 8.0, 3.0, 0, -40, [], offset_hz=-47200)
        self.assertEqual(status.snapshot()['carrier_offset_hz'], -47200)
        status.set_hardware(False, None, None, None, 0, None, [], offset_hz=-47200)
        self.assertIsNone(status.snapshot()['carrier_offset_hz'])

    def test_new_oscillator_is_sent_to_the_running_service_once(self):
        tuner = backend()
        with patch.object(tuner, 'api') as api:
            tuner.service_offset_khz = 9750000
            tuner.apply_lnb()
            api.assert_not_called()                    # nothing changed
            tuner.lnb_lo = 9750.047
            tuner.apply_lnb()
            api.assert_called_once_with('POST', 'lnb', {'lnb_offset_khz': 9750047})
            tuner.apply_lnb()
            self.assertEqual(api.call_count, 1)        # the same value is not sent again

    def test_second_channel_follows_the_first_ones_service(self):
        tuner = backend(channel=2)
        tuner.lnb_lo = 9750.047
        with patch.object(tuner, 'api') as api:
            tuner.apply_lnb()
            api.assert_not_called()


if __name__ == '__main__':
    unittest.main()
