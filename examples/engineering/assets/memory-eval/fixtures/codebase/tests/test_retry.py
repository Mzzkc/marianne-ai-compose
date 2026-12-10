import unittest

from tallybox import retry


class RetryTest(unittest.TestCase):
    def test_backoff_doubles(self):
        self.assertEqual([retry.delay_ms(n) for n in (1, 2, 3)], [250, 500, 1000])
