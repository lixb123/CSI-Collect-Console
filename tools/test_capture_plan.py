from __future__ import annotations

import json
import tempfile
import unittest
from collections import Counter
from queue import Queue
from unittest.mock import patch
from pathlib import Path

from capture_plan import PLAN_SCHEMA_VERSION, build_plan, save_plan


class CapturePlanTest(unittest.TestCase):
    def test_block_plan_is_balanced_and_reproducible(self):
        first = build_plan(order_condition='A_block', actions=['static', 'sit down'],
                           repeats_per_action=2, groups=2, duration_s=10, rest_s=3, seed=7)
        second = build_plan(order_condition='A_block', actions=['static', 'sit down'],
                            repeats_per_action=2, groups=2, duration_s=10, rest_s=3, seed=7)
        self.assertEqual(first.items, second.items)
        self.assertEqual([item.label for item in first.items],
                         ['static', 'static', 'sit down', 'sit down'] * 2)
        self.assertEqual(first.trial_count, 8)
        self.assertEqual(first.estimated_seconds, 8 * 10 + 7 * 3)

    def test_random_plan_changes_order_but_preserves_counts(self):
        plan = build_plan(order_condition='B_random', actions=['a', 'b', 'c'],
                          repeats_per_action=3, groups=1, seed=42)
        labels = [item.label for item in plan.items]
        self.assertEqual({label: labels.count(label) for label in {'a', 'b', 'c'}},
                         {'a': 3, 'b': 3, 'c': 3})
        self.assertNotEqual(labels, ['a'] * 3 + ['b'] * 3 + ['c'] * 3)

    def test_save_plan_contains_schema_and_items(self):
        plan = build_plan(order_condition='C_common_test', actions=['x', 'y'], seed=1)
        with tempfile.TemporaryDirectory() as temp:
            path = save_plan(plan, Path(temp) / 'plan.json')
            payload = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual(payload['schema_version'], PLAN_SCHEMA_VERSION)
        self.assertEqual(len(payload['items']), plan.trial_count)
        self.assertEqual(payload['items'][0]['trial_index'], 1)

    def test_invalid_plan_parameters_fail_fast(self):
        with self.assertRaises(ValueError):
            build_plan(order_condition='A_block', actions=['only'])
        with self.assertRaises(ValueError):
            build_plan(order_condition='unknown', actions=['a', 'b'])
        with self.assertRaises(ValueError):
            build_plan(order_condition='A_block', actions=['a', 'b'], rest_s=-1)

    def test_random_six_trial_blocks_are_balanced(self):
        for kind in ('B_random', 'C_common_test'):
            plan = build_plan(order_condition=kind, actions=['static', 'sit down', 'stand up'], seed=123)
            for offset in range(0, 18, 6):
                self.assertEqual(Counter(item.label for item in plan.items[offset:offset+6]),
                                 Counter({'static': 2, 'sit down': 2, 'stand up': 2}))

    def test_gui_does_not_advance_until_trial_is_saved(self):
        import os
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PyQt5.QtWidgets import QApplication
        from esp_csi_tool import DataGraphicalWindow, SerialConnectionController
        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as temp:
            controller = SerialConnectionController(Queue(), Queue(), 'LLTF', None, temp)
            with patch.object(DataGraphicalWindow, 'save_gui_config'):
                window = DataGraphicalWindow(controller, data_root=temp)
                plan = build_plan(order_condition='B_random', actions=['static', 'sit down'], repeats_per_action=1)
                window.active_capture_plan = plan
                window.active_plan_path = save_plan(plan, Path(temp) / 'plan.json')
                window.active_plan_sha256 = 'test-plan'
                window.plan_items = list(plan.items)
                window.plan_running = True
                window.plan_item_index = 0
                window.collect_current_trial = 1
                window.collect_total_trials = 2
                with patch.object(window, 'start_collection_wait') as wait:
                    window.collect_trial_finished()
                    self.assertEqual(window.plan_item_index, 0)
                    self.assertTrue(window.plan_waiting_result)
                    wait.assert_not_called()
                    window.confirm_plan_trial({'status': 'complete', 'quality_flag': 'pass'})
                    self.assertEqual(window.plan_item_index, 1)
                    wait.assert_called_once_with(plan.rest_s)
                window.plan_waiting_result = True
                window.confirm_plan_trial({'status': 'incomplete', 'quality_flag': 'invalid'})
                self.assertFalse(window.plan_running)
                self.assertTrue(window.pushButton_collect_start.isEnabled())
                window.close()
                app.processEvents()

    def test_static_trial_cue_keeps_participant_still(self):
        import os
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PyQt5.QtWidgets import QApplication
        from esp_csi_tool import DataGraphicalWindow, SerialConnectionController
        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as temp:
            controller = SerialConnectionController(Queue(), Queue(), 'LLTF', None, temp)
            with patch.object(DataGraphicalWindow, 'save_gui_config'):
                window = DataGraphicalWindow(controller, data_root=temp)
                window.language = 'zh'
                window.active_capture_plan = build_plan(
                    order_condition='A_block', actions=['static', 'sit down'])
                window.plan_running = True
                window.collect_current_trial = 1
                window.collect_total_trials = 18
                window.collect_duration_remaining = 7
                window.collection_action_override = 'static'
                window.collect_action_label = 'static'
                with patch.object(window, 'show_collect_overlay') as overlay:
                    window.show_current_collection_trial()
                    self.assertIn('全程保持站立静止', overlay.call_args.args[1])
                    self.assertNotIn('执行动作', overlay.call_args.args[1])
                while not window.serial_queue_write.empty():
                    window.serial_queue_write.get_nowait()
                window.collect_duration_remaining = 8
                window.collect_duration_tick()
                event = window.serial_queue_write.get_nowait()
                self.assertEqual(event['event'], 'action_cue')
                self.assertEqual(event['planned_label'], 'static')
                self.assertEqual(event['cue_instruction'], 'remain_standing_still')
                window.plan_running = False
                window.close()
                app.processEvents()


if __name__ == '__main__':
    unittest.main()
