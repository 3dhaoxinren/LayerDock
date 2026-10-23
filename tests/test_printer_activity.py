import copy
import unittest
from types import SimpleNamespace

from marsdesk.sdcp import is_printer_idle, printer_activity


class PrinterActivityTests(unittest.TestCase):
    def info(self, version):
        return SimpleNamespace(protocol_version=version)

    def test_completed_v1_result_is_idle_without_rewriting_raw_status(self):
        status = dict(CurrentStatus=1, PrintInfo=dict(Status=16, CurrentLayer=457,
                      TotalLayer=457, CurrentTicks=3609416, TotalTicks=3609416))
        original = copy.deepcopy(status)
        for current in (0, 1, [1], '1'):
            with self.subTest(current=current):
                status['CurrentStatus'] = current
                result = printer_activity(status, self.info('V1.0.0'))
                self.assertEqual(result, dict(idle=True, completed=True,
                                              print_active=False, label='打印完成'))
                self.assertTrue(is_printer_idle(status, self.info('V1.0.0')))
        status['CurrentStatus'] = 1
        self.assertEqual(status, original)

    def test_completion_codes_are_protocol_specific(self):
        for version, code in (('V1.0.0', 16), ('V3.0.0', 9)):
            for current in (1, [1], [0]):
                result = printer_activity(dict(CurrentStatus=current, PrintInfo={'Status': code}), self.info(version))
                self.assertTrue(result['completed'])
                self.assertTrue(result['idle'])
        for version, code in (('V1.0.0', 9), ('V3.0.0', 16), ('V2.0.0', 16)):
            self.assertFalse(is_printer_idle(dict(CurrentStatus=1, PrintInfo={'Status': code}), self.info(version)))
        self.assertFalse(is_printer_idle(dict(CurrentStatus=1, PrintInfo={'Status': 16})))

    def test_last_layer_and_elapsed_time_do_not_mean_finished(self):
        for version, codes in (('V1.0.0', (0, 2, 3, 4, 9, 15, 17)),
                               ('V3.0.0', tuple(range(9)) + (10,))):
            for code in codes:
                with self.subTest(version=version, code=code):
                    status = dict(CurrentStatus=1, PrintInfo=dict(Status=code,
                                  CurrentLayer=457, TotalLayer=457, CurrentTicks=100, TotalTicks=100))
                    self.assertFalse(is_printer_idle(status, self.info(version)))

    def test_other_tasks_override_retained_completed_print(self):
        for version, code in (('V1.0.0', 16), ('V3.0.0', 9)):
            for current in (2, 3, 4, 99, [0, 2], [1, 2], [0, 1, 4]):
                with self.subTest(version=version, current=current):
                    result = printer_activity(dict(CurrentStatus=current, PrintInfo={'Status': code}), self.info(version))
                    self.assertFalse(result['idle'])
                    self.assertFalse(result['completed'])
                    self.assertFalse(result['print_active'])

    def test_missing_and_malformed_status_never_release_queue(self):
        for current in (None, '', [], [0, None], -1, False, 0.5, {}, '0' * 5000):
            with self.subTest(current=str(current)[:50]):
                result = printer_activity(dict(CurrentStatus=current, PrintInfo={'Status': 16}), self.info('V1.0.0'))
                self.assertFalse(result['idle'])
                self.assertFalse(result['print_active'])
        self.assertFalse(is_printer_idle({'CurrentStatus': [0, 1]}))
        self.assertFalse(is_printer_idle(None))


if __name__ == '__main__':
    unittest.main()
