import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

import hours

IL = ZoneInfo('Asia/Jerusalem')


def at(hour, minute=0):
    return datetime(2026, 12, 11, hour, minute, tzinfo=IL)


class HoursTests(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(hours.parse('13:00-23:30'), ('13:00', '23:30'))
        self.assertEqual(hours.parse(' 9:00 – 22:00 '), ('09:00', '22:00'))
        for bad in ('', '13:00', '13:00-13:00', '25:00-23:00', 'a-b', '9-10'):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    hours.parse(bad)

    def test_window_is_half_open(self):
        window = ('14:00', '23:00')
        self.assertTrue(hours.is_open(window, at(14, 0)))
        self.assertTrue(hours.is_open(window, at(22, 59)))
        self.assertFalse(hours.is_open(window, at(23, 0)))
        self.assertFalse(hours.is_open(window, at(13, 59)))

    def test_overnight_window(self):
        window = ('22:00', '02:00')
        self.assertTrue(hours.is_open(window, at(23, 30)))
        self.assertTrue(hours.is_open(window, at(1, 59)))
        self.assertFalse(hours.is_open(window, at(2, 0)))
        self.assertFalse(hours.is_open(window, at(12, 0)))

    def test_no_window_means_any_hour(self):
        self.assertTrue(hours.is_open(None, at(3, 0)))

    def test_next_open(self):
        self.assertEqual(hours.next_open(('14:00', '23:00'), at(9, 30)).strftime('%H:%M'), '14:00')

    def test_the_window_is_read_in_israel_time_whatever_the_clock_zone(self):
        utc = datetime(2026, 12, 11, 12, 30, tzinfo=ZoneInfo('UTC'))  # 14:30 in Israel (winter)
        self.assertTrue(hours.is_open(('14:00', '23:00'), utc))

    def test_the_window_follows_israel_clock_changes(self):
        from datetime import timezone
        window = ('13:00', '23:30')
        # Israel summer time (UTC+3) ends on 2026-10-25: 10:30 UTC is 13:30 before it and 12:30 after it.
        self.assertTrue(hours.is_open(window, datetime(2026, 10, 24, 10, 30, tzinfo=timezone.utc)))
        self.assertFalse(hours.is_open(window, datetime(2026, 10, 25, 10, 30, tzinfo=timezone.utc)))
        self.assertTrue(hours.is_open(window, datetime(2026, 10, 25, 11, 30, tzinfo=timezone.utc)))


if __name__ == '__main__':
    unittest.main()
