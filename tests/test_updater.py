import json
import socketserver
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import updater
import web


OLD, NEW = '1'*40, '2'*40
BEFORE, AFTER = (updater.releases.IMAGE+'@sha256:'+char*64 for char in '12')
SPEC = ('mdh', 'volume', 'mdh_data', 'mdh_admin', 'fingerprint')


class HostTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir='/tmp')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        logs = patch('updater.print', create=True)
        self.logs = logs.start()
        self.addCleanup(logs.stop)
        with patch.object(updater.Compose, 'config', return_value=SPEC):
            updater.initialize(self.root)
        self.host = updater.Controller(self.root)
        self.request = dict(action='update', token=self.host.token, current=OLD, revision=NEW)
        self.compose = self.host.compose
        self.compose.config = lambda pin: SPEC
        self.compose.running = lambda rev, spec, pin: BEFORE if rev == OLD else AFTER
        self.compose.prepare = lambda rev, pin: pin or AFTER
        self.switched = []

        def switch(pin, rev, spec):
            self.switched.append((pin, rev))
            self.compose.file.write_text(updater.override(pin))

        self.compose.switch = switch
        check = patch('updater.releases.check_fresh', return_value=dict(status='available', latest=dict(revision=NEW)))
        self.fresh = check.start()
        self.addCleanup(check.stop)

    def deploy(self, state, **fields):
        code, reply = self.host.dispatch(dict(self.request, **fields))
        self.assertEqual(code, 202, reply)
        self.host.worker.join(timeout=3)
        self.assertFalse(self.host.worker.is_alive())
        saved = json.loads(self.host.path.read_text())
        self.assertEqual(saved['operation']['id'], reply['operation']['id'])
        self.assertEqual(saved['operation']['state'], state)
        self.assertNotIn(self.host.token, str(saved))
        self.assertNotIn(self.host.token, str(self.logs.call_args_list))

    def test_unix_socket_authentication_and_only_one_active_request(self):
        sock = str(self.root/'.mdh-updater/run/control.sock')
        latch = threading.Event()
        self.compose.prepare = lambda *args: AFTER if latch.wait(timeout=3) else None
        with patch('web.UPDATE_SOCKET', sock), socketserver.UnixStreamServer(sock, updater.RequestHandler) as server:
            server.controller = self.host
            thread = threading.Thread(target=server.serve_forever, args=(0.01,))
            thread.start()
            try:
                for code, extra in [(403, {'token': 'x'*43}), (400, {'action': 'other'}), (400, {'revision': 'latest'}),
                                    (400, {'image': 'other'}), (409, {'action': 'rollback'})]:
                    self.assertEqual(web.updater_request(**dict(self.request, **extra))[0], code)
                self.fresh.assert_not_called()
                self.assertEqual(web.updater_request(**self.request)[0], 202)
                self.assertEqual(web.updater_request(**self.request)[0], 409)
                self.assertEqual(web.updater_request(action='status')[1]['operation']['state'], 'running')
            finally:
                latch.set()
                server.shutdown()
                thread.join()
                if self.host.worker:
                    self.host.worker.join(timeout=3)
        self.assertEqual(self.switched, [(AFTER, NEW)])

    def test_private_state_persists_and_rollback_only_uses_prior_deployments(self):
        with self.assertRaises(updater.Refused):
            updater.initialize(self.root)
        self.assertEqual(self.host.path.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.host.path.parent/'token').stat().st_mode & 0o777, 0o600)
        self.deploy('success')
        status = updater.Controller(self.root).dispatch(dict(action='status'))[1]
        self.assertEqual(status['history'], [dict(revision=OLD, version='sha-1111111')])
        self.assertNotIn(BEFORE, str(status))
        self.deploy('success', action='rollback', current=NEW, revision=OLD)
        self.fresh.assert_called_once_with(OLD)
        self.assertEqual(self.switched, [(AFTER, NEW), (BEFORE, OLD)])
        self.assertEqual(self.host.state['history'], [])

    def test_serve_rotates_a_separate_web_credential_and_cleans_up_on_exit(self):
        folder = self.host.path.parent
        credential = folder/'run/web.token'
        control = folder/'run/control.sock'
        self.assertEqual(web.UPDATE_TOKEN, Path(updater.SOCKET_DIR)/credential.name)
        tokens = []

        def use_web_credential():
            with patch('web.UPDATE_TOKEN', credential):
                token = web.update_token()
            self.assertRegex(token, r'^[A-Za-z0-9_-]{43}$')
            self.assertNotEqual(token, self.host.token)
            self.assertEqual(credential.stat().st_mode & 0o777, 0o444)
            self.assertEqual(control.stat().st_mode & 0o777, 0o666)
            if tokens:
                self.assertEqual(self.host.dispatch(dict(self.request, token=tokens[-1]))[0], 403)
                self.deploy('success', action='rollback', current=NEW, revision=OLD, token=token)
            else:
                self.deploy('success', token=token)
            tokens.append(token)
            self.assertNotIn(token, self.host.path.read_text())
            self.assertNotIn(token, str(self.host.dispatch(dict(action='status'))))
            self.assertNotIn(token, str(self.logs.call_args_list))
            raise KeyboardInterrupt

        with patch.object(socketserver.UnixStreamServer, 'serve_forever', side_effect=use_web_credential):
            for _ in range(2):
                with self.assertRaises(KeyboardInterrupt):
                    updater.serve(folder, self.host)
                self.assertFalse(control.exists())
                self.assertFalse(credential.exists())
                self.assertEqual(self.host.dispatch(dict(self.request, token=tokens[-1]))[0], 403)
                self.assertEqual((folder/'token').read_text().strip(), self.host.token)
                self.assertEqual((folder/'token').stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.switched, [(AFTER, NEW), (BEFORE, OLD)])

    def test_serve_requires_private_state_and_approved_mounts(self):
        folder = self.host.path.parent
        with patch.object(socketserver, 'UnixStreamServer') as server:
            for path, unsafe in ((folder, 0o755), (folder/'token', 0o644), (folder/'run', 0o777)):
                original = path.stat().st_mode & 0o777
                path.chmod(unsafe)
                with self.subTest(path=path), self.assertRaises(updater.Refused):
                    updater.serve(folder, self.host)
                path.chmod(original)
            changed = (*SPEC[:-1], 'changed')
            self.compose.config = lambda pin: changed
            with self.assertRaises(updater.Refused):
                updater.serve(folder, self.host)
            server.assert_not_called()
            self.assertFalse((folder/'run/web.token').exists())
        with patch.object(updater, 'ROOT', self.root), patch.object(updater.Compose, 'config', return_value=changed), \
                patch.object(sys, 'argv', ['updater.py', 'approve-config']):
            updater.main()
        self.assertEqual(tuple(updater.Controller(self.root).state['spec']), changed)

    def test_unapproved_version_config_drift_and_pull_error_do_not_switch(self):
        self.deploy('failed', revision='3'*40)
        with patch.object(self.compose, 'config', return_value=(*SPEC[:-1], 'changed')):
            self.deploy('failed')
        with patch.object(self.compose, 'config', side_effect=[SPEC, (*SPEC[:-1], 'changed')]):
            self.deploy('failed')
        with patch.object(self.compose, 'prepare', side_effect=TimeoutError()):
            self.deploy('failed')
        self.assertEqual(self.switched, [])

    def test_failed_health_check_restores_pinned_previous_image(self):
        switch = self.compose.switch

        def fail_new(pin, rev, spec):
            switch(pin, rev, spec)
            if pin == AFTER:
                raise TimeoutError('unhealthy')

        self.compose.switch = fail_new
        self.deploy('restored')
        self.assertEqual(self.switched, [(AFTER, NEW), (BEFORE, OLD)])
        self.assertEqual(self.host.state['pin'], BEFORE)
        self.assertIsNone(self.host.state['pending'])

    def test_interrupted_switch_locks_out_web_until_explicit_host_recovery(self):
        self.host.state['operation'] = {'id': 'partial'}
        self.host.record('running', 'pending', pending=dict(old=BEFORE, new=AFTER, revision=OLD, spec=SPEC))
        self.compose.file.write_text('operator edits')
        restarted = updater.Controller(self.root)
        restarted.compose = self.compose
        self.assertFalse(restarted.dispatch(dict(action='status'))[1]['enabled'])
        self.assertEqual(restarted.dispatch(self.request)[0], 409)
        restarted.recover()
        self.assertEqual(self.compose.file.read_text(), 'operator edits')
        self.assertTrue(restarted.state['pending'])
        self.compose.file.write_text(updater.override(AFTER))
        restarted.recover()
        self.assertEqual(self.switched, [(BEFORE, OLD)])
        self.assertEqual(restarted.state['operation']['state'], 'restored')
