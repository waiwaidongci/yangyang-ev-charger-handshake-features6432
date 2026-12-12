import json
from pathlib import Path
import unittest

from service import policy


class Charging(unittest.TestCase):
    def setUp(self):
        data = json.loads((Path(__file__).parents[1] / 'fixtures/inputs.json').read_text())
        self.raw = data['rows']
        self.frames = [policy.validate(row) for row in self.raw[:-1]]
        self.request = policy.query(data['query'])

    def choose(self, **changes):
        return policy.decide(self.frames, self.request | changes)

    def test_reconnection_wins_over_old_high_sequence(self):
        self.assertEqual(self.choose()['generation'], 4)
        self.assertEqual(self.choose()['sequence'], 2)

    def test_vehicle_limit(self):
        self.assertEqual(self.choose(vehicle_w=67000)['power_w'], 67000)

    def test_unsupported_latest_masks_previous(self):
        self.frames.append(self.frames[3] | {'outlet': 'A', 'boot': 5})
        self.assertEqual(self.choose()['rejected']['A'], 'unknown_schema')

    def test_bad_handshake_rejected(self):
        with self.assertRaises(ValueError):
            policy.validate(self.raw[-1])

    def test_existing_busy_status_never_advertised(self):
        self.frames.pop(0)
        self.assertEqual(self.choose()['rejected']['A'], 'state_charging')

    def test_legacy_power_conversion(self):
        self.frames.pop(0)
        self.assertEqual(self.choose(fresh_s=30)['power_w'], 60000)

    def test_event_older_than_grace_ignored(self):
        self.assertEqual(self.choose(at=1100)['used'], [])

    def test_grace_withholds_power(self):
        self.frames.pop(0)
        self.assertIsNone(self.choose()['power_w'])

    def test_conflicting_latest_sequence(self):
        self.frames.append(self.frames[0] | {'id': 'bad', 'watts': 1000})
        self.assertEqual(self.choose()['rejected']['A'], 'sequence_conflict')

    def test_future_and_other_stations_ignored(self):
        self.assertEqual(self.choose(at=900)['used'], [])
        self.assertEqual(self.choose(station='other')['used'], [])

    def test_connector_gate(self):
        self.assertEqual(self.choose(plug='Type2')['rejected']['A'], 'connector_mismatch')

    def test_regression_blocks_offer(self):
        self.frames.append(self.frames[0] | {'id': 'second', 'seq': 3, 'seen': 990})
        self.assertEqual(self.choose()['rejected']['A'], 'clock_regression')
