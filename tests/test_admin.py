import io
import json
import os
import sys
import tempfile
import threading
import unittest
from contextlib import ExitStack, closing
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import ANY, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import admin
import web


LOGIN = dict(username='admin', password='local-test-only-password')


class DashboardCase(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.dict(os.environ))
        os.environ.pop('MDH_ADMIN_USER', None)
        os.environ.pop('MDH_ADMIN_HOST', None)
        self.logs = self.stack.enter_context(patch('web.print', create=True))
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.folder = self.root/'.mdh-admin'
        self.secrets = {LOGIN['password']}
        self.cookie = ''

    def serve(self, password=LOGIN['password'], *, initial=False, host='hub.example'):
        if password is not None:
            self.secrets.add(password)
            admin.set_password(self.folder, password, initial=initial)
        if host:
            os.environ['MDH_ADMIN_HOST'] = host
        self.server = web.DashboardServer(('127.0.0.1', 0), self.root/'data', web.DEFAULT_STATIC, admin_dir=self.folder)
        self.host = host or f'127.0.0.1:{self.server.server_port}'
        self.origin = ('https://' if host else 'http://')+self.host
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def request(self, expected, path, body=None, *, method=None, **extra):
        method = method or ('GET' if body is None else 'POST')
        headers = {'Host': self.host, 'Cookie': self.cookie}
        if method in ('POST', 'DELETE'):
            headers.update({'Origin': self.origin, 'Sec-Fetch-Site': 'same-origin'})
        if body is not None:
            headers['Content-Type'] = 'application/json'
            if not isinstance(body, bytes):
                body = json.dumps(body)
        headers.update(extra)
        headers = {key: value for key, value in headers.items() if value is not None}
        with closing(HTTPConnection(*self.server.server_address, timeout=5)) as conn:
            conn.request(method, path, body, headers)
            response = conn.getresponse()
            data = response.read()
            self.assertEqual(response.status, expected, data)
            static = expected == 200 and method == 'GET' and not path.startswith(('/api/', '/healthz'))
            self.assertRegex(response.getheader('Cache-Control', ''), 'no-cache|no-store' if static else 'no-store')
            for secret in self.secrets:
                self.assertNotIn(secret, str((data, response.getheaders(), self.logs.call_args_list)))
            return response.headers, data

    def login(self, account=LOGIN):
        headers, data = self.request(200, '/login', account)
        self.assertTrue(json.loads(data)['ok'])
        cookie = headers['Set-Cookie']
        if self.origin.startswith('https://'):
            self.assertTrue(cookie.startswith('__Host-mdh-admin='))
            self.assertIn('Secure', cookie)
        else:
            self.assertTrue(cookie.startswith('mdh-admin='))
            self.assertNotIn('Secure', cookie)
        self.assertIn('Path=/', cookie)
        self.assertIn('HttpOnly', cookie)
        self.assertRegex(cookie, 'SameSite=(Strict|Lax)')
        self.cookie = cookie.split(';')[0]
        self.request(204, '/api/session')


class AdminTests(DashboardCase):
    def test_import_preserves_an_existing_account_without_exposing_or_overwriting_it(self):
        old = self.root/'legacy'
        admin.set_password(old, 'old-test', allow_short=True)
        record = (old/'password').read_text()
        output = io.StringIO()

        def migrate(text):
            with patch.dict(os.environ, MDH_ADMIN_DIR=str(self.folder)), patch('sys.stdout', output), \
                    patch('sys.stdin', io.StringIO(text)), patch.object(sys, 'argv', ['admin.py', 'import-hash']):
                admin.main()

        with self.assertRaises(ValueError):
            migrate('not a password record')
        self.assertFalse((self.folder/'password').exists())
        migrate(record)
        self.assertNotIn(record.strip(), output.getvalue())
        self.assertEqual((self.folder/'password').stat().st_mode & 0o777, 0o600)
        admin.set_password(old, LOGIN['password'])
        with self.assertRaises(ValueError):
            migrate((old/'password').read_text())
        self.assertEqual((self.folder/'password').read_text(), record)
        self.serve(password=None)
        self.login(dict(LOGIN, password='old-test'))
        self.server.sessions = admin.Sessions(self.folder)  # Recreate Web with only its volume retained.
        self.request(401, '/api/session')
        self.login(dict(LOGIN, password='old-test'))

    def test_unconfigured_dashboard_only_exposes_login_and_health(self):
        self.serve(password=None)
        self.assertIn(b'data-unconfigured', self.request(200, '/login')[1])
        self.request(503, '/login', LOGIN)
        self.assertEqual(json.loads(self.request(200, '/healthz')[1])['status'], 'ok')
        for path in ('/login.css', '/login.js'):
            self.request(200, path)
        for path in ('/', '/index.html'):
            self.assertEqual(self.request(302, path)[0]['Location'], '/login')
        for path in ('/app.js', '/styles.css', '/charts.js', '/updates.js', '/api/session', '/api/overview',
                     '/api/version', '/api/watchlist', '/api/symbols/BTCUSDT', '/api/symbols/BTCUSDT/candles'):
            with self.subTest(path=path):
                self.request(401, path)
        self.request(401, '/api/overview', method='HEAD')
        admin.set_password(self.folder, LOGIN['password'])
        self.assertNotIn(b'data-unconfigured', self.request(200, '/login')[1])
        self.login()
        self.request(200, '/')
        self.request(200, '/updates.js')
        self.request(200, '/api/overview')

    def test_single_admin_and_revocable_session(self):
        self.serve()
        path = self.folder/'password'
        self.assertEqual(self.folder.stat().st_mode & 0o777, 0o700)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(LOGIN['password'].encode(), path.read_bytes())
        self.request(200, '/login')
        self.request(401, '/updates.js')
        self.request(401, '/api/session')
        self.request(403, '/login', LOGIN, Host='another.example', Origin='https://another.example')
        self.request(403, '/login', LOGIN, Origin='http://hub.example')
        self.request(403, '/login', LOGIN, Origin=None)
        self.request(403, '/login', LOGIN, **{'Sec-Fetch-Site': 'cross-site'})
        self.request(400, '/login', LOGIN, **{'Content-Type': 'text/plain'})
        self.request(401, '/login', dict(LOGIN, username='guest'))
        self.request(401, '/login', dict(LOGIN, password='wrong-password'))
        self.login()
        self.request(403, '/logout', method='POST', Origin='https://other.example')
        self.request(204, '/api/session')
        headers, _ = self.request(200, '/logout', method='POST')
        self.assertIn('Max-Age=0', headers['Set-Cookie'])
        self.request(401, '/api/session')
        self.request(401, '/api/overview')

    @patch('web.update_watch', return_value={'changed': True})
    def test_watchlist_mutations_require_session_and_same_origin(self, update_watch):
        self.serve()
        path = '/api/watchlist'
        symbol = dict(symbol='BTCUSDT')
        self.request(401, path, symbol)
        self.request(401, path+'/BTCUSDT', method='DELETE')
        self.login()
        for extra in ({'Origin': None}, {'Origin': 'https://other.example'}, {'Sec-Fetch-Site': 'same-site'}):
            self.request(403, path, symbol, **extra)
            self.request(403, path+'/BTCUSDT', method='DELETE', **extra)
        self.request(400, path, symbol, **{'Content-Type': 'text/plain'})
        update_watch.assert_not_called()
        self.request(201, path, symbol, **{'Sec-Fetch-Site': None})
        update_watch.assert_called_once_with(self.root/'data', 'BTCUSDT', now=ANY)
        self.request(200, path+'/BTCUSDT', method='DELETE')
        update_watch.assert_called_with(self.root/'data', 'BTCUSDT', remove=True)

    def test_expiration_and_password_rotation_revoke_sessions(self):
        self.serve()
        with self.assertRaises(ValueError):
            admin.set_password(self.folder, 'too short')
        self.login()
        with patch('admin.time.monotonic', return_value=admin.time.monotonic()+admin.LIFETIME+1):
            self.request(401, '/api/session')
        self.login()
        new_password = 'replacement-local-test-only'
        self.secrets.add(new_password)
        admin.set_password(self.folder, new_password)
        self.request(401, '/api/session')
        self.request(401, '/login', LOGIN)
        self.login(dict(LOGIN, password=new_password))

    def test_invalid_or_readable_credentials_fail_closed(self):
        self.serve()
        password = self.folder/'password'
        self.login()
        password.write_text('invalid')
        self.request(401, '/api/session')
        self.request(503, '/login', LOGIN)
        admin.set_password(self.folder, LOGIN['password'])
        self.login()
        password.chmod(0o644)
        self.request(401, '/api/session')
        self.request(503, '/login', LOGIN)

    def test_single_custom_username_and_explicit_local_reset(self):
        account = dict(username='OnlyUser_7', password='local-8!')
        self.secrets.add(account['password'])
        with self.assertRaises(ValueError):
            admin.set_password(self.folder, account['password'])
        with self.assertRaises(ValueError):
            admin.set_password(self.folder, 'short', allow_short=True)
        admin.set_password(self.folder, account['password'], allow_short=True)
        os.environ['MDH_ADMIN_USER'] = account['username']
        self.serve(password=None)
        _, page = self.request(200, '/login')
        self.assertNotIn(account['username'].encode(), page)
        self.assertNotIn(b'data-initial', page)
        self.request(401, '/login', dict(account, username='admin'))
        self.request(401, '/login', dict(account, username=account['username'].lower()))
        self.login(account)
        with patch.dict(os.environ, MDH_ADMIN_USER=''):
            with self.assertRaises(ValueError):
                admin.Sessions(self.folder)

    def test_throttle_releases_after_one_minute(self):
        self.serve()
        for _ in range(6):
            self.request(401, '/login', dict(LOGIN, password='wrong-password'))
        self.assertEqual(self.request(429, '/login', LOGIN)[0]['Retry-After'], '60')
        with patch('admin.time.monotonic', return_value=admin.time.monotonic()+61):
            self.login()

    def test_first_login_requires_private_code_replaced_by_password(self):
        initial = 't'*32
        body = dict(username='admin', password=initial, newPassword=LOGIN['password'])
        self.serve(initial, initial=True)
        self.assertNotIn(initial, (self.folder/'password').read_text())
        self.assertIn(b'data-initial', self.request(200, '/login')[1])
        self.request(400, '/login', dict(username='admin', password=initial))
        self.request(401, '/login', dict(body, password='invalid'))
        self.request(400, '/login', dict(body, newPassword=initial))
        self.request(400, '/login', dict(body, newPassword='short'))
        self.request(401, '/api/session')
        with patch('admin.time.time', return_value=admin.time.time()+admin.INITIAL_LIFETIME+1):
            self.request(410, '/login', body)
        self.login(body)
        self.request(200, '/logout', method='POST')
        self.server.sessions = admin.Sessions(self.folder)
        self.assertNotIn(b'data-initial', self.request(200, '/login')[1])
        self.request(400, '/login', body)
        self.request(401, '/login', dict(username='admin', password=initial))
        with self.assertRaises(ValueError):
            admin.set_password(self.folder, initial, initial=True)
        self.login()
