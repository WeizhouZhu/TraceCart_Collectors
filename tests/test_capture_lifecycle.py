import unittest

from tracecart_common.managed_runtime import _verdict_passed


class AuthoritativeVerdictTests(unittest.TestCase):
    def test_model_success_does_not_override_authoritative_verdict(self):
        self.assertFalse(_verdict_passed({"status": "incomplete", "qualityPassed": True}))
        self.assertFalse(_verdict_passed(None))
        self.assertFalse(_verdict_passed({"status": "passed", "qualityPassed": False}))
        self.assertTrue(_verdict_passed({"status": "passed", "qualityPassed": True}))
