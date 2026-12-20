import json
import subprocess
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import updater


SHA = 'a'*40
IMAGE = 'ghcr.io/baoyuy/marketdatahub'
PIN = IMAGE+'@sha256:'+'b'*64
ID = 'sha256:'+'c'*64
FOREIGN = 'ghcr.io/fork/marketdatahub@sha256:'+'d'*64
SERVICES = ('collector', 'verifier', 'web')


class ComposeUpdateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.compose = updater.Compose(root)
        self.compose.docker = self.docker
        self.compose.file.write_text(updater.override(None))
        self.services = {}
        self.volumes = {'hub-data': dict(name='hub_data'), 'hub-admin': dict(name='hub_admin')}
        self.containers = []
        for name in SERVICES:
            self.services[name] = dict(image=IMAGE+':latest', volumes=[
                dict(type='volume', source='hub-data', target='/app/data')])
            labels = {'com.docker.compose.project': 'hub', 'com.docker.compose.project.working_dir': str(root),
                      'com.docker.compose.service': name}
            self.containers.append(dict(Image=ID, Config=dict(Labels=labels), State=dict(Health=dict(Status='healthy')),
                                        Mounts=[dict(Name='hub_data', Destination='/app/data', Type='volume', RW=True)]))
        run = str(root/'.mdh-updater/run')
        self.services['web']['volumes'].extend([
            dict(type='volume', source='hub-admin', target='/app/.mdh-admin'),
            dict(type='bind', source=run, target=updater.SOCKET_DIR, read_only=True)])
        self.containers[-1]['Mounts'].extend([
            dict(Name='hub_admin', Destination='/app/.mdh-admin', Type='volume', RW=True),
            dict(Source=run, Destination=updater.SOCKET_DIR, Type='bind', RW=False)])
        self.image = dict(Id=ID, RepoDigests=[FOREIGN, PIN], Config={
            'Labels': {'org.opencontainers.image.revision': SHA, 'io.marketdatahub.auth': 'embedded-v1'},
            'Env': ['MDH_REVISION='+SHA]})
        self.pinned = deepcopy(self.image)
        self.missing = set()
        self.commands = []

    def docker(self, *args, **kwargs):
        self.commands.append(args)
        if args[:2] == ('compose', 'config'):
            return json.dumps(dict(name='hub', services=self.services, volumes=self.volumes))
        if args[:2] == ('compose', 'ps'):
            return '\n'.join(SERVICES[:len(self.containers)])
        if args[:2] == ('container', 'inspect'):
            return json.dumps(self.containers)
        if args[:2] == ('image', 'inspect'):
            if args[-1] in self.missing:
                raise subprocess.CalledProcessError(1, args)
            return json.dumps([self.pinned if args[-1] == PIN else self.image])
        if args[0] == 'pull':
            self.missing.discard(args[-1])
            return ''
        if args[:2] == ('compose', 'up'):
            return ''
        self.fail(f'Unexpected Docker command: {args}')

    def test_pull_uses_official_tag_and_validates_both_revisions_and_digest(self):
        self.assertEqual(self.compose.prepare(SHA, None), PIN)
        self.assertIn(('pull', '--quiet', IMAGE+':sha-aaaaaaa'), self.commands)
        self.assertIn(('image', 'inspect', PIN), self.commands)
        for obj, key, value in [(self.image['Config'], 'Labels', {}), (self.image['Config'], 'Env', []),
                                (self.image, 'RepoDigests', [FOREIGN]), (self.pinned, 'Id', 'other')]:
            with self.subTest(field=key), patch.dict(obj, {key: value}):
                with self.assertRaises(updater.Refused):
                    self.compose.prepare(SHA, None)

    def test_rollback_prefers_offline_digest_and_never_pulls_untrusted_images(self):
        with self.assertRaises(updater.Refused):
            self.compose.prepare(SHA, FOREIGN)
        self.assertEqual(self.commands, [])
        self.assertEqual(self.compose.prepare(SHA, PIN), PIN)
        self.assertFalse(any(cmd[0] == 'pull' for cmd in self.commands))
        self.missing.add(PIN)
        self.assertEqual(self.compose.prepare(SHA, PIN), PIN)
        self.assertIn(('pull', '--quiet', PIN), self.commands)

    def test_login_is_required_before_updating_rolling_back_or_restoring_an_image(self):
        spec = self.compose.config(None)
        del self.image['Config']['Labels']['io.marketdatahub.auth']
        self.pinned['Config']['Labels']['io.marketdatahub.auth'] = 'external'
        for action, args in ((self.compose.prepare, (SHA, None)), (self.compose.prepare, (SHA, PIN)),
                             (self.compose.running, (SHA, spec, None)), (self.compose.switch, (PIN, SHA, spec))):
            with self.subTest(action=action, args=args), self.assertRaisesRegex(updater.Refused, '内置管理员登录'):
                action(*args)
        self.assertEqual(self.compose.file.read_text(), updater.override(None))
        self.assertFalse(any(cmd[:2] == ('compose', 'up') for cmd in self.commands))

    def test_running_requires_matching_healthy_containers_and_actual_mounts(self):
        spec = self.compose.config(None)
        self.assertEqual(self.compose.running(SHA, spec, None), PIN)
        web = self.containers[-1]
        for obj, key, value in [(web, 'Image', 'other'), (web['Config']['Labels'], 'com.docker.compose.service', 'verifier'),
                                (web['Config']['Labels'], 'com.docker.compose.project', 'other'),
                                (web['State']['Health'], 'Status', 'starting'), (web['Mounts'][0], 'RW', False),
                                (web['Mounts'][0], 'Name', 'wrong'), (web['Mounts'][1], 'RW', False),
                                (web['Mounts'][1], 'Name', 'hub_data'), (web['Mounts'][2], 'RW', True),
                                (self.containers[0], 'Mounts', web['Mounts']), (self.pinned, 'Id', 'other')]:
            with self.subTest(field=key), patch.dict(obj, {key: value}):
                with self.assertRaises(updater.Refused):
                    self.compose.running(SHA, spec, PIN)
        self.containers.pop()
        with self.assertRaises(updater.Refused):
            self.compose.running(SHA, spec, PIN)

    def test_refuse_changed_override_unsafe_socket_and_mixed_volumes(self):
        self.compose.file.write_text('services: {}')
        with self.assertRaises(updater.Refused):
            self.compose.config(None)
        self.compose.file.write_text(updater.override(None))
        data, _, socket = self.services['web']['volumes']
        socket['read_only'] = False
        with self.assertRaises(updater.Refused):
            self.compose.config(None)
        socket['read_only'] = True
        data['source'] = 'other'
        with self.assertRaises(updater.Refused):
            self.compose.config(None)

    def test_private_volumes_must_be_distinct_and_only_mounted_in_web(self):
        web = self.services['web']
        data, admin, socket = web['volumes']
        collector = self.services['collector']
        for obj, key, value in [(admin, 'type', 'bind'), (admin, 'read_only', True), (admin, 'source', 'hub-data'),
                                (self.volumes['hub-admin'], 'name', 'hub_data'), (web, 'volumes', [data, socket]),
                                (collector, 'volumes', [data, dict(admin, target='/other')]),
                                (collector, 'volumes', [data, socket])]:
            with self.subTest(field=key), patch.dict(obj, {key: value}), self.assertRaises(updater.Refused):
                self.compose.config(None)
        web['volumes'].pop()
        self.assertEqual(self.compose.config(None, initial=True)[3], 'hub_admin')
        web['volumes'].pop()
        with self.assertRaises(updater.Refused):
            self.compose.config(None, initial=True)

    def test_bind_mount_must_not_expose_deployment_files_or_updater_state(self):
        for folder in ('data', '.', '.mdh-updater'):
            path = self.compose.root/folder
            path.mkdir(exist_ok=True)
            for service in self.services.values():
                service['volumes'][0].update(type='bind', source=str(path))
            if folder == 'data':
                self.assertEqual(self.compose.config(None)[1:3], ('bind', str(path)))
            else:
                with self.assertRaises(updater.Refused):
                    self.compose.config(None)

    def test_switch_allows_only_image_changes_and_checks_health_without_build_or_pull(self):
        spec = self.compose.config(None)
        for service in self.services.values():
            service['image'] = PIN
        self.compose.switch(PIN, SHA, spec)
        self.assertEqual(self.compose.file.read_text(), updater.override(PIN))
        up, = [cmd for cmd in self.commands if cmd[:2] == ('compose', 'up')]
        self.assertIn('--no-build', up)
        self.assertEqual(up[up.index('--pull')+1], 'never')
        self.assertIn('--wait', up)
        self.assertTrue(set(SERVICES).issubset(up))
        self.assertTrue(any(cmd[:2] == ('container', 'inspect') for cmd in self.commands))
        self.commands.clear()
        self.services['collector']['user'] = '0:0'
        with self.assertRaises(updater.Refused):
            self.compose.switch(PIN, SHA, spec)
        self.assertFalse(any(cmd[:2] == ('compose', 'up') for cmd in self.commands))
