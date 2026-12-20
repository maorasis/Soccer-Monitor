import logging
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import httpx

from broker import auth_failure, describe_failure, redact
from notify import ErrorAlertHandler, Notifier
from trader import env_or, open_alerts_db


class Recorder:
    def __init__(self, ok=True):
        self.posts, self.ok = [], ok

    def post(self, url, json=None, timeout=None):
        self.posts.append((url, json))
        if not self.ok:
            raise httpx.ConnectError('down')
        return httpx.Response(200, json={'ok': True, 'result': {}}, request=httpx.Request('POST', url))


class NotifierTests(unittest.TestCase):
    def test_a_keyed_message_is_throttled(self):
        http = Recorder()
        notifier = Notifier(http, 'tok', '1')
        self.assertTrue(notifier.send('a', key='k', every=60))
        self.assertFalse(notifier.send('b', key='k', every=60))
        self.assertTrue(notifier.send('c', key='other', every=60))
        self.assertEqual(len(http.posts), 2)

    def test_a_failed_send_reports_false(self):
        self.assertFalse(Notifier(Recorder(ok=False), 'tok', '1').send('a'))

    def test_without_a_token_nothing_is_sent(self):
        http = Recorder()
        self.assertFalse(Notifier(http, '', '').send('a'))
        self.assertEqual(http.posts, [])

    def test_error_logs_reach_telegram_once_per_call_site(self):
        http = Recorder()
        logger = logging.getLogger('test.errors')
        logger.propagate = False
        logger.addHandler(ErrorAlertHandler(Notifier(http, 'tok', '1')))
        for _ in range(3):
            logger.error('failed %s', 'x')
        self.assertEqual(len(http.posts), 1)
        self.assertIn('UNDER TRADER ERROR', http.posts[0][1]['text'])


class RedactionTests(unittest.TestCase):
    def test_url_paths_with_keys_are_removed(self):
        text = redact('GET https://rpc.example.com/v2/SECRETKEY123 failed')
        self.assertNotIn('SECRETKEY123', text)
        self.assertIn('rpc.example.com', text)

    def test_describe_failure_has_host_and_status_but_no_url(self):
        request = httpx.Request('GET', 'https://clob.polymarket.com/books?x=secret')
        exc = httpx.HTTPStatusError('boom', request=request, response=httpx.Response(503, request=request))
        text = describe_failure(exc)
        self.assertIn('clob.polymarket.com', text)
        self.assertIn('503', text)
        self.assertNotIn('secret', text)

    def test_only_401_and_403_are_auth_failures(self):
        request = httpx.Request('GET', 'https://x.test/')
        for status, expected in ((401, True), (403, True), (429, False), (500, False)):
            exc = httpx.HTTPStatusError('e', request=request, response=httpx.Response(status, request=request))
            self.assertEqual(auth_failure(exc), expected, status)
        self.assertFalse(auth_failure(ValueError('x')))


class AlertsDatabaseTests(unittest.TestCase):
    def test_the_soccer_database_is_opened_read_only(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'alerts.sqlite3'
            source = sqlite3.connect(path)
            source.execute('CREATE TABLE alert_log (id INTEGER)')
            source.commit()
            source.close()
            db = open_alerts_db(path)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM alert_log').fetchone()[0], 0)
            with self.assertRaises(sqlite3.OperationalError):
                db.execute('INSERT INTO alert_log VALUES (1)')
            db.close()


class EnvTests(unittest.TestCase):
    def test_a_blank_setting_uses_the_default(self):
        import os
        os.environ['UNDER_TEST_BLANK'] = ''
        self.assertEqual(env_or('UNDER_TEST_BLANK', 'fallback'), 'fallback')
        os.environ['UNDER_TEST_BLANK'] = ' x '
        self.assertEqual(env_or('UNDER_TEST_BLANK', 'fallback'), 'x')
        del os.environ['UNDER_TEST_BLANK']
        self.assertEqual(env_or('UNDER_TEST_BLANK', 'fallback'), 'fallback')


if __name__ == '__main__':
    unittest.main()
