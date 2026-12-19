import json
import os
import sys
import tempfile
import threading
import unittest
from contextlib import ExitStack
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import web


CURRENT = dict(revision='a'*40, version='v1.0.0')
TARGET = dict(revision='b'*40, version='sha-bbbbbbb')
UPDATE = dict(action='update', revision=TARGET['revision'])
TOKEN = 'test_token-'+'z'*32


class VersionApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.server = web.DashboardServer(('127.0.0.1', 0), directory.name, web.DEFAULT_STATIC)
        cls.addClassCleanup(cls.server.server_close)
        thread = threading.Thread(target=cls.server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        cls.addClassCleanup(thread.join)
        cls.addClassCleanup(cls.server.shutdown)

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, MDH_REVISION=CURRENT['revision'], MDH_VERSION=CURRENT['version']))
        self.check = stack.enter_context(patch('web.releases.check'))
        self.updater = stack.enter_context(patch('web.updater_request'))
        self.logs = stack.enter_context(patch('web.print', create=True))

    def request(self, expected, body=None, query='', **overrides):
        headers = {}
        if body is not None:
            headers = {'Origin': f'http://127.0.0.1:{self.server.server_port}', 'X-MDH-Token': TOKEN,
                       'Content-Type': 'application/json', 'Sec-Fetch-Site': 'same-origin', **overrides}
            headers = {key: value for key, value in headers.items() if value is not None}
            if not isinstance(body, bytes):
                body = json.dumps(body)
        connection = HTTPConnection(*self.server.server_address, timeout=3)
        try:
            connection.request('GET' if body is None else 'POST', '/api/version'+query, body, headers)
            response = connection.getresponse()
            data = response.read()
            self.assertEqual(response.status, expected, data)
            self.assertEqual(response.getheader('Cache-Control'), 'no-store')
            self.assertNotIn(TOKEN, str((data, response.getheaders(), self.logs.call_args_list)))
            return json.loads(data)
        finally:
            connection.close()

    def test_local_build_and_absent_host_are_read_only(self):
        with patch.dict(os.environ, MDH_REVISION=''):
            self.assertFalse(self.request(200)['enabled'])
            self.request(503, UPDATE)
            self.updater.assert_not_called()
        self.updater.side_effect = OSError(TOKEN)
        self.assertEqual(self.request(200), dict(current=CURRENT, enabled=False, history=[], operation=None))
        self.request(503, UPDATE)
        self.check.assert_not_called()

    def test_check_is_explicit_and_independent_of_host(self):
        self.updater.return_value = (503, {})
        self.check.return_value = dict(status='available', latest=TARGET, warning=None)
        for value, force in [('1', False), ('force', True)]:
            result = self.request(200, query='?check='+value)
            self.assertFalse(result['enabled'])
            self.assertEqual(result['latest'], TARGET)
            self.check.assert_called_with(CURRENT['revision'], force=force)

    def test_reject_untrusted_origins_and_headers_before_contacting_host(self):
        for headers in [{'Origin': None}, {'Origin': 'https://other.example'},
                        {'Origin': 'http://hub.example', 'Host': 'hub.example'},
                        {'Sec-Fetch-Site': 'cross-site'}, {'X-MDH-Token': None}, {'X-MDH-Token': 'short'}]:
            with self.subTest(headers=headers):
                self.request(403, UPDATE, **headers)
        self.request(400, UPDATE, **{'Content-Type': 'text/plain'})
        self.updater.assert_not_called()

    def test_reject_invalid_actions_and_payloads(self):
        for body in [b'', b'{', b' '*513, [], {}, dict(UPDATE, action='restart'), dict(UPDATE, token=TOKEN),
                     dict(UPDATE, revision='latest'), dict(UPDATE, revision=None), dict(UPDATE, current='c'*40)]:
            with self.subTest(body=body):
                self.request(400, body)
        self.updater.assert_not_called()

    def test_forward_authorized_actions_and_poll_without_token(self):
        operation = dict(id='1', state='running', message='正在切换镜像')
        for action, headers in [('update', {}), ('rollback', {'Origin': 'https://hub.example', 'Host': 'hub.example'})]:
            self.updater.return_value = (202, dict(operation=operation))
            self.assertEqual(self.request(202, dict(UPDATE, action=action), **headers)['operation'], operation)
            self.updater.assert_called_with(action=action, current=CURRENT['revision'], revision=TARGET['revision'], token=TOKEN)
        state = dict(enabled=True, history=[TARGET], operation=operation)
        self.updater.return_value = (200, dict(state, token=TOKEN))
        self.assertEqual(self.request(200), dict(state, current=CURRENT))
        self.updater.assert_called_with(action='status')
        self.check.assert_not_called()
        self.updater.return_value = (403, dict(error='口令无效'))
        self.assertEqual(self.request(403, UPDATE)['error'], '口令无效')
