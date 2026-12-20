import json
import os
import sys
from pathlib import Path
from unittest.mock import call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import web

if __package__:
    from .test_admin import DashboardCase
else:
    from test_admin import DashboardCase


CURRENT = dict(revision='a'*40, version='v1.0.0')
TARGET = dict(revision='b'*40, version='sha-bbbbbbb')
UPDATE = dict(action='update', revision=TARGET['revision'])
TOKEN = 'test_token-'+'z'*32
STATE = dict(enabled=True, history=[TARGET], operation=None)


class VersionApiTests(DashboardCase):
    def setUp(self):
        super().setUp()
        os.environ.update(MDH_REVISION=CURRENT['revision'], MDH_VERSION=CURRENT['version'])
        self.check = self.stack.enter_context(patch('web.releases.check'))
        self.updater = self.stack.enter_context(patch('web.updater_request', return_value=(200, STATE)))
        self.token = self.root/'token'
        self.token.write_text(TOKEN+'\n')
        self.token.chmod(0o600)
        self.secrets.add(TOKEN)
        self.stack.enter_context(patch('web.UPDATE_TOKEN', self.token))
        self.serve(host=None)

    def version(self, expected, body=None, query='', **headers):
        if body is not None:
            headers.setdefault('X-MDH-Action', 'update')
        return json.loads(self.request(expected, '/api/version'+query, body, **headers)[1])

    def test_version_checks_and_actions_require_a_live_session(self):
        self.version(401, query='?check=1')
        self.version(401, UPDATE)
        self.login()
        self.request(200, '/logout', method='POST')
        self.version(401, UPDATE)
        self.check.assert_not_called()
        self.updater.assert_not_called()

    def test_local_build_and_absent_host_are_read_only(self):
        self.login()
        with patch.dict(os.environ, MDH_REVISION=''):
            self.assertFalse(self.version(200)['enabled'])
            self.version(503, UPDATE)
            self.updater.assert_not_called()
        self.updater.side_effect = OSError(TOKEN)
        self.assertEqual(self.version(200), dict(current=CURRENT, enabled=False, history=[], operation=None,
                                                admin=True, oneClick=False))
        self.version(503, UPDATE)
        self.check.assert_not_called()

    def test_check_is_explicit_and_independent_of_host(self):
        self.login()
        self.updater.return_value = (503, {})
        self.check.return_value = dict(status='available', latest=TARGET, warning=None)
        for value, force in [('1', False), ('force', True)]:
            result = self.version(200, query='?check='+value)
            self.assertFalse(result['enabled'])
            self.assertFalse(result['oneClick'])
            self.assertEqual(result['latest'], TARGET)
            self.assertIsInstance(result['serverTime'], int)
            self.check.assert_called_with(CURRENT['revision'], force=force,
                                          display_path=self.root/'data/release-display.json')

    def test_reject_untrusted_origins_and_headers_before_contacting_host(self):
        self.login()
        for headers in [{'Origin': None}, {'Origin': 'null'}, {'Origin': 'https://other.example'},
                        {'Origin': 'http://hub.example', 'Host': 'hub.example'},
                        {'Sec-Fetch-Site': 'cross-site'}, {'X-MDH-Token': TOKEN},
                        {'X-MDH-Action': None}, {'X-MDH-Action': 'rollback'}]:
            with self.subTest(headers=headers):
                self.version(403, UPDATE, **headers)
        self.version(400, UPDATE, **{'Content-Type': 'text/plain'})
        self.updater.assert_not_called()

    def test_reject_invalid_actions_and_payloads(self):
        self.login()
        for body in [b'', b'{', b' '*513, [], {}, dict(UPDATE, action='restart'), dict(UPDATE, token=TOKEN),
                     dict(UPDATE, revision='latest'), dict(UPDATE, revision=None), dict(UPDATE, current='c'*40)]:
            with self.subTest(body=body):
                self.version(400, body)
        self.updater.assert_not_called()

    def test_disabled_updater_or_bad_token_disables_one_click(self):
        self.login()
        self.updater.return_value = (200, dict(STATE, enabled=False))
        self.assertFalse(self.version(200)['oneClick'])
        self.version(503, UPDATE)
        self.updater.return_value = (200, STATE)
        for token in ('invalid', '!'*43, None):
            with self.subTest(token=token):
                if token is None:
                    self.token.unlink()
                else:
                    self.token.write_text(token)
                result = self.version(200)
                self.assertTrue(result['enabled'])
                self.assertFalse(result['oneClick'])
                self.version(503, UPDATE)
        for request in self.updater.call_args_list:
            self.assertEqual(request, call(action='status'))

    def test_update_and_rollback_read_the_current_server_token(self):
        self.login()
        operation = dict(id='1', state='running', message='正在切换镜像')
        for action, token in [('update', TOKEN), ('rollback', 'r'*43)]:
            self.secrets.add(token)
            self.token.write_text(token+'\n')
            self.updater.side_effect = [(200, STATE), (202, dict(operation=operation, token=token))]
            payload = dict(UPDATE, action=action)
            result = self.version(202, payload, **{'X-MDH-Action': action})
            self.assertEqual(result, dict(operation=operation))
            self.assertEqual(self.updater.call_args_list, [call(action='status'),
                             call(**payload, current=CURRENT['revision'], token=token)])
            self.updater.reset_mock()
        state = dict(STATE, operation=operation)
        self.updater.side_effect = [(200, dict(state, token=TOKEN))]
        self.assertEqual(self.version(200), dict(state, current=CURRENT, admin=True, oneClick=True))
        self.updater.assert_called_once_with(action='status')
        self.check.assert_not_called()

    def test_updater_conflicts_are_public_but_internal_failures_are_private(self):
        self.login()
        self.updater.side_effect = [(200, STATE), (409, dict(error='已有任务', token=TOKEN))]
        self.assertEqual(self.version(409, UPDATE), dict(error='已有任务'))
        for failure in [(403, dict(error=TOKEN)), OSError(TOKEN)]:
            self.updater.side_effect = [(200, STATE), failure]
            self.version(503, UPDATE)
