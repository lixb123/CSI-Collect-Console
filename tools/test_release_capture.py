"""Integration checks for the portable research collector release."""
import base64
import csv
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from queue import Queue
from unittest.mock import patch


class ReleaseCaptureTest(unittest.TestCase):
    def test_password_redaction_hides_escaped_and_truncated_arguments(self):
        from esp_csi_tool import DataGraphicalWindow, redact_console_password
        for password in ['plain123', 'alpha"beta123', 'with spaces 123', 'slash\\"tail123']:
            with self.subTest(password=password):
                command = ('wifi_config --ssid "TEST" --password '
                           + DataGraphicalWindow._console_quote(password) + ' --info')
                self.assertEqual(redact_console_password(command),
                                 'wifi_config --ssid "TEST" --password [redacted] --info')
        self.assertEqual(redact_console_password('wifi_config --password "unfinished secret'),
                         'wifi_config --password [redacted]')
        self.assertEqual(redact_console_password('wifi_config --password=unquoted123'),
                         'wifi_config --password=[redacted]')

    def test_first_frame_keeps_plan_context_and_trial_artifacts_verify(self):
        import esp_csi_tool as gui
        from experiment_capture import sha256_file
        config = {'participant_id': 'P001', 'session_id': 'PLAN01', 'room_id': 'R01',
                  'receiver_id': 'RX01', 'router_id': 'AP01',
                  'target_mac': 'aa:bb:cc:dd:ee:ff', 'require_static_baseline': False,
                  'acquisition_gate_enabled': False}
        with tempfile.TemporaryDirectory() as temp:
            previous = Path.cwd()
            os.chdir(temp)
            try:
                read_q, write_q = Queue(), Queue()
                write_q.put({'type': 'capture_context', 'context': {
                    'protocol_id': 'pilot-v1', 'order_condition': 'B_random',
                    'planned_trial_index': 7, 'random_seed': 123,
                    'planned_label': 'static', 'plan_sha256': 'predeclared'}})
                write_q.put('radar --collect_number 1 --collect_tagets static --collect_duration 1000')
                lines = []
                for i in range(3):
                    row = {key: 0 for key in gui.CSI_DATA_COLUMNS_NAMES}
                    row.update(type='CSI_DATA', seq=i, timestamp=i*10,
                               taget='static' if i < 2 else 'unknown', taget_seq=1,
                               mac=config['target_mac'], local_timestamp=i*10000,
                               len=104, rssi=-50, data=base64.b64encode(bytes([3, 4]*52)).decode())
                    handle = io.StringIO()
                    csv.writer(handle).writerow([row[key] for key in gui.CSI_DATA_COLUMNS_NAMES])
                    lines.append(handle.getvalue().encode())

                class FakeSerial:
                    is_open = True
                    def __init__(self): self.rows = iter(lines)
                    def flushInput(self): pass
                    def write(self, value): return len(value)
                    def close(self): self.is_open = False
                    def readline(self):
                        value = next(self.rows, None)
                        if value is None:
                            write_q.put('exit')
                            return b''
                        return value

                with patch.object(gui.serial, 'Serial', return_value=FakeSerial()):
                    gui.serial_handle(read_q, write_q, 'FAKE', config, str(Path(temp)/'data'))
                sidecar = next(Path('data').rglob('*.meta.json'))
                data = json.loads(sidecar.read_text(encoding='utf-8'))
                self.assertEqual(data['recording']['planned_trial_index'], 7)
                self.assertEqual(data['recording']['random_seed'], 123)
                self.assertEqual(data['recording']['plan_sha256'], 'predeclared')
                self.assertGreater(data['recording']['actual_stop_ms'], 0)
                self.assertGreater(data['protocol_context']['first_frame_host_monotonic_ns'], 0)
                hash_file = next(Path('data').rglob('*.sha256.json'))
                hashes = json.loads(hash_file.read_text(encoding='utf-8'))
                self.assertEqual(len(hashes), 5)
                for name, expected in hashes.items():
                    self.assertEqual(sha256_file(hash_file.parent / name), expected, name)
                serial_log = next(Path('data').rglob('*.serial.log')).read_text(encoding='utf-8')
                self.assertIn('CSI_DATA,0', serial_log)
            finally:
                os.chdir(previous)
