import os
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import releases


OLD = '1'*40
NEW = '2'*40
OFFICIAL = dict(full_name='baoyuy/MarketDataHub')


def run(**fields):
    return {**dict(id=17, run_number=2, event='push', head_sha=NEW, head_branch='main',
                   path='.github/workflows/container.yml', status='completed', conclusion='success',
                   repository=OFFICIAL, head_repository=OFFICIAL), **fields}


class ReleasesTests(unittest.TestCase):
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
