import os
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import releases


OLD = '1'*40
NEW = '2'*40
OFFICIAL = dict(full_name='baoyuy/MarketDataHub')


def run(**fields):
    return {**dict(id=17, run_number=2, event='push', head_sha=NEW, head_branch='main',
                   path='.github/workflows/container.yml', status='completed', conclusion='success',
                   repository=OFFICIAL, head_repository=OFFICIAL), **fields}


def available():
    return [dict(workflow_runs=[run()]), dict(status='ahead', merge_base_commit=dict(sha=OLD))]


RELEASE = dict(tag_name='v1.5.0', draft=False, prerelease=False, target_commitish='main',
               html_url='https://example.org/not-official', body='新功能\n第二行')
TAGS = [dict(name='v1.5.0', commit=dict(sha=NEW))]


class ReleasesTests(unittest.TestCase):
    @patch('releases._cache', None)
    @patch('releases._github')
    def test_persist_only_display_hints_and_recheck_the_actual_build(self, github):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'release-display.json'
            github.side_effect = available()+[RELEASE,TAGS]+available()+[TimeoutError()]
            first = releases.check(OLD, display_path=path)
            self.assertFalse(first['cached'])
            self.assertTrue(releases.check(OLD, display_path=path)['cached'])
            self.assertNotIn('available', path.read_text())
            releases._cache = None
            second = releases.check(OLD, display_path=path)
            self.assertTrue(second['notesCached'])
            self.assertEqual(second['latest'], first['latest'])
            self.assertEqual(github.call_count, 6)
            releases._cache = None
            offline = releases.check(OLD, display_path=path)
            self.assertIsNone(offline['latest'])
            self.assertEqual(offline['lastSeen']['version'], 'v1.5.0')
            self.assertEqual(offline['status'], 'unknown')
            releases._cache = None
            github.side_effect = [dict(workflow_runs=[run(head_sha='3'*40)]), available()[1], RELEASE, TAGS]
            self.assertNotIn('release', releases.check(OLD, display_path=path)['latest'])

    @patch('releases._cache', None)
    @patch('releases.time.time', return_value=1000)
    @patch('releases._github')
    def test_restart_cooldown_never_authorizes_upgrade_or_caches_host(self, github, clock):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'display'
            path.write_text('{bad')
            limited = releases.RateLimited(Mock(getheader={'Retry-After':'900'}.get))
            github.side_effect = available()+[limited]+available()+available()+[RELEASE,TAGS]
            self.assertEqual(releases.check(OLD, display_path=path)['status'], 'available')
            releases._cache = None
            retry = releases.check(OLD, force=True, display_path=path)
            self.assertIsNone(retry['latest'])
            self.assertEqual(retry['retryAt'], 1900000)
            self.assertEqual(github.call_count, 3)
            self.assertEqual(releases.check_fresh(OLD)['status'], 'available')
            clock.return_value = 1901
            self.assertEqual(releases.check(OLD, display_path=path)['status'], 'available')

    def test_build_identity(self):
        with patch.dict(os.environ, MDH_REVISION=OLD, MDH_VERSION='v1.20.0'):
            self.assertEqual(releases.current(), dict(revision=OLD, version='v1.20.0'))
            for tag in ('main', 'v1.02.3', 'v1.0.0-dev', ''):
                os.environ['MDH_VERSION'] = tag
                self.assertEqual(releases.current()['version'], 'sha-1111111')
            for invalid in ('', 'B'*40, OLD+'0', OLD+'\n'):
                os.environ['MDH_REVISION'] = invalid
                self.assertEqual(releases.current(), dict(revision=None, version='本地构建'))
        self.assertEqual(releases.IMAGE, 'ghcr.io/baoyuy/marketdatahub')

    @patch('releases._github')
    def test_only_successful_official_main_images(self, github):
        invalid = [dict(event='pull_request'), dict(head_branch='next'), dict(path='other.yml'),
                   dict(conclusion='failure'), dict(status='in_progress'), dict(repository=None),
                   dict(head_repository=dict(full_name='fork/MarketDataHub')), dict(head_sha='../'),
                   dict(id='https://example.org'), dict(id=True)]
        github.return_value = dict(workflow_runs=[run(run_number=3, **fields) for fields in invalid])
        self.assertEqual(releases.check_fresh(OLD)['status'], 'unknown')
        github.return_value['workflow_runs'].extend([
            run(run_number=1, head_sha=OLD), run(event='workflow_dispatch', html_url='https://example.org')])
        self.assertEqual(releases.check_fresh(NEW), dict(status='current', warning=None, latest=dict(
            revision=NEW, version='sha-2222222', url='https://github.com/baoyuy/MarketDataHub/actions/runs/17')))
        self.assertEqual(releases.check_fresh(None)['status'], 'local')
        self.assertEqual(releases.check_fresh('../')['status'], 'local')
        self.assertTrue(all(call.args == (releases.RUNS,) for call in github.call_args_list))

    @patch('releases._github')
    def test_only_proven_descendants_are_upgrade_candidates(self, github):
        for status, base, expected in [('ahead', OLD, 'available'), ('behind', OLD, 'unknown'),
                                        ('diverged', OLD, 'unknown'), ('ahead', NEW, 'unknown')]:
            github.side_effect = [dict(workflow_runs=[run()]), dict(status=status, merge_base_commit=dict(sha=base))]
            result = releases.check_fresh(OLD)
            github.assert_called_with(f'compare/{OLD}...{NEW}?per_page=1')
            self.assertEqual(result['status'], expected)
            if expected == 'unknown':
                self.assertIsNone(result['latest'])
                self.assertTrue(result['warning'])

    @patch('releases._cache', None)
    @patch('releases._github')
    def test_web_only_release_metadata_for_verified_tag_with_matching_commit(self, github):
        github.side_effect = available()+[RELEASE, TAGS]+available()
        result = releases.check(OLD)
        self.assertEqual(result['latest']['release'], dict(version='v1.5.0', notes=RELEASE['body'],
            url='https://github.com/baoyuy/MarketDataHub/releases/tag/v1.5.0'))
        self.assertEqual([call.args[0] for call in github.call_args_list[2:]], ['releases/latest', 'tags?per_page=30'])
        result['latest']['release']['version'] = 'edited'
        self.assertEqual(releases.check(OLD, force=True)['latest']['release']['version'], 'v1.5.0')
        self.assertEqual(github.call_count, 4)
        result['latest'].pop('release')
        self.assertEqual(releases.check_fresh(OLD), result)
        self.assertEqual(github.call_count, 6)

    @patch('releases._github')
    def test_optional_release_failures_or_mismatches_never_change_an_approved_target(self, github):
        for extra in ([OSError('offline')], [None], [dict(RELEASE, draft=True)], [dict(RELEASE, prerelease=True)],
                      [dict(RELEASE, tag_name='../next')], [dict(RELEASE, tag_name=None)],
                      [RELEASE, TimeoutError()], [RELEASE, [{'name': 'v1.5.0', 'commit': None}]],
                      [dict(RELEASE, target_commitish=NEW), [dict(name='v1.5.0', commit=dict(sha=OLD))]],
                      [RELEASE, [dict(name='v1.5.1', commit=dict(sha=NEW))]]):
            with self.subTest(extra=extra), patch('releases._cache', None):
                github.side_effect = available()+extra
                result = releases.check(OLD)
                self.assertEqual(result, dict(status='available', warning=None, latest=dict(revision=NEW,
                    version='sha-2222222', url='https://github.com/baoyuy/MarketDataHub/actions/runs/17')))

    @patch('releases._cache', None)
    @patch('releases._github')
    def test_release_notes_are_bounded_utf8_plain_text(self, github):
        github.side_effect = available()+[dict(RELEASE, body='\ud800\u202e\0'+('好'*1000)), TAGS]
        self.assertEqual(releases.check(OLD)['latest']['release']['notes'], '好'*499+'…')

    @patch('releases.time.time', return_value=1000)
    @patch('releases.HTTPSConnection')
    def test_rate_limit_headers_and_network_errors_are_distinct(self, connect, clock):
        response = connect.return_value.getresponse.return_value
        for status, headers, expected in [
            (429, {}, 1120), (429, {'Retry-After': '240'}, 1240),
            (403, {'X-RateLimit-Remaining': '0', 'X-RateLimit-Reset': '1570'}, 1570),
            (403, {'Retry-After': '300', 'X-RateLimit-Reset': '2000'}, 1300),
            (429, {'Retry-After': '9'*10000}, 1120), (429, {'Retry-After': '99999'}, 4600)
        ]:
            response.status = status
            response.getheader.side_effect = headers.get
            result = releases.check_fresh(OLD)
            self.assertEqual(result['retryAt'], expected*1000)
            self.assertIn('限流', result['warning'])
            self.assertIsNone(result['latest'])
        response.status = 403
        response.getheader.side_effect = {}.get
        response.read.return_value = b'{"message":"You have exceeded a secondary rate limit."}'
        self.assertIn('限流', releases.check_fresh(OLD)['warning'])
        response.read.return_value = b'{"message":"Forbidden"}'
        self.assertNotIn('限流', releases.check_fresh(OLD)['warning'])
        connect.side_effect = TimeoutError('private network')
        with patch('releases._cache', None):
            result = releases.check(OLD)
            self.assertIn('网络', result['warning'])
            self.assertNotIn('private network', result['warning'])
            self.assertEqual(result['retryAt'], 1120000)

    @patch('releases.time.time', return_value=1000)
    @patch('releases.time.monotonic')
    @patch('releases._github')
    def test_manual_refresh_obeys_rate_limit_even_if_only_notes_failed(self, github, monotonic, clock):
        headers = {'Retry-After': '900'}
        limited = releases.RateLimited(Mock(getheader=headers.get))
        for responses in ([limited], [available()[0], limited], available()+[limited]):
            with self.subTest(responses=responses), patch('releases._cache', None):
                monotonic.return_value = 0
                github.reset_mock()
                github.side_effect = responses+available()+[RELEASE, TAGS]
                result = releases.check(OLD)
                self.assertEqual(result['status'], 'available' if len(responses) == 3 else 'unknown')
                self.assertEqual(result['retryAt'], 1900000)
                monotonic.return_value = 120
                self.assertEqual(releases.check(OLD, force=True), result)
                monotonic.return_value = 899
                self.assertEqual(releases.check(OLD, force=True)['status'], 'unknown')
                self.assertEqual(github.call_count, len(responses))
                monotonic.return_value = 900
                self.assertEqual(releases.check(OLD)['latest']['release']['version'], 'v1.5.0')

    @patch('releases.HTTPSConnection')
    def test_network_errors_redirects_and_oversized_or_invalid_responses_fail_closed(self, connect):
        connection = connect.return_value
        response = connection.getresponse.return_value
        for code, data in [(302, b''), (403, b''), (200, b'bad json'), (200, b'[]'),
                           (200, b'x'*(releases.MAX_BYTES+1)), (200, TimeoutError('private details'))]:
            response.status = code
            response.read.side_effect = [data]
            result = releases.check_fresh(NEW)
            self.assertEqual(result['status'], 'unknown')
            self.assertIsNone(result['latest'])
            self.assertNotIn('private details', result['warning'])
        connect.assert_called_with('api.github.com', timeout=4)
        response.read.assert_called_with(releases.MAX_BYTES+1)
        self.assertEqual(connect.call_count, connection.close.call_count)

    @patch('releases._cache', None)
    @patch('releases.time.monotonic', return_value=10)
    @patch('releases._github', return_value=dict(workflow_runs=[run()]))
    def test_shared_cache_manual_refresh_errors_and_host_bypass(self, github, clock):
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(releases.check, [NEW]*10))
        self.assertEqual(github.call_count, 1)
        results[0]['latest']['version'] = 'modified'
        self.assertEqual(releases.check(NEW, force=True)['latest']['version'], 'sha-2222222')
        clock.return_value += 120
        releases.check(NEW)
        self.assertEqual(github.call_count, 1)
        github.side_effect = OSError('unavailable')
        self.assertEqual(releases.check(NEW, force=True)['status'], 'unknown')
        github.side_effect = None
        self.assertEqual(releases.check(NEW, force=True)['status'], 'unknown')
        self.assertEqual(github.call_count, 2)
        self.assertEqual(releases.check_fresh(NEW)['status'], 'current')
        clock.return_value += 120
        self.assertEqual(releases.check(NEW)['status'], 'current')
        self.assertEqual(github.call_count, 4)
        self.assertEqual(releases.check(None)['status'], 'local')
