"""Optional Linux host service. Only this process, never the dashboard, runs Docker."""

import argparse
import fcntl
import hashlib
import json
import os
import re
import secrets
import signal
import socketserver
import stat
import subprocess
import sys
import threading
from pathlib import Path

import releases
from atomic_file import write_atomic


ROOT = Path(__file__).resolve().parent
SERVICES = ('collector', 'verifier', 'web')
PIN = re.compile(re.escape(releases.IMAGE)+r'@sha256:[a-f0-9]{64}')
SOCKET_DIR = '/run/mdh-updater'
ADMIN_DIR = '/app/.mdh-admin'
OVERRIDE = 'compose.override.yaml'


class Refused(Exception):
    """Only fixed, non-sensitive messages may be passed through to the dashboard."""


def require(condition, message):
    if not condition:
        raise Refused(message)


def override(pin):
    require(not pin or PIN.fullmatch(pin), '镜像摘要无效。')
    services = {name: {'image': pin} for name in SERVICES} if pin else {'web': {}}
    services['web']['volumes'] = [f'./.mdh-updater/run:{SOCKET_DIR}:ro']
    # JSON is valid Compose YAML. Only replace an exact copy of our own file.
    return json.dumps({'services': services}, indent=2)+'\n'


class Compose:
    def __init__(self, root):
        self.root = root
        self.file = root/OVERRIDE

    def docker(self, *args, timeout=30):
        return subprocess.run(['docker', *args], cwd=self.root, check=True, text=True,
                              stdout=subprocess.PIPE, timeout=timeout).stdout

    def expected_mounts(self, kind, source, admin, initial=False):
        mounts = {name: {'/app/data': (kind, source, True)} for name in SERVICES}
        mounts['web'][ADMIN_DIR] = ('volume', admin, True)
        if not initial:
            mounts['web'][SOCKET_DIR] = ('bind', str(self.root/'.mdh-updater/run'), False)
        return mounts

    def config(self, pin, initial=False):
        if not initial:
            require(not self.file.is_symlink() and self.file.read_text() == override(pin),
                    'Compose 覆盖文件已变化，请先在部署机核对。')
        spec = json.loads(self.docker('compose', 'config', '--format', 'json'))
        services = spec['services']
        require(set(services) == set(SERVICES), '只支持标准的三服务 Compose 部署。')
        refs = {info.pop('image') for info in services.values()}
        require(len(refs) == 1 and (refs == {pin} if pin else next(iter(refs)).startswith(
            (releases.IMAGE+':', releases.IMAGE+'@'))), '请确认三个服务都使用官方 GHCR 镜像。')
        mounts = {}
        for name, info in services.items():
            mounts[name] = {}
            for mount in info.get('volumes', []):
                kind, source = mount['type'], mount.get('source')
                if kind == 'volume':
                    source = spec.get('volumes', {}).get(source, {}).get('name')
                mounts[name][mount['target']] = (kind, source, not mount.get('read_only'))
        web = mounts['web']
        require('/app/data' in web and ADMIN_DIR in web, 'Web 需要数据卷和管理员专用卷。')
        kind, source, _ = web['/app/data']
        require(kind in ('volume', 'bind') and source, '请检查数据卷配置。')
        if kind == 'bind':
            data = Path(source).resolve()
            require(data.is_dir() and not self.root.is_relative_to(data)
                    and not data.is_relative_to(self.root/'.mdh-updater'), '数据目录无效或与部署配置重叠。')
        admin = web[ADMIN_DIR][1]
        require(admin and admin != source and mounts == self.expected_mounts(kind, source, admin, initial),
                '请检查标准挂载配置，管理员专用卷及只读更新目录只能挂载到 Web。')
        fingerprint = hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()
        return spec['name'], kind, source, admin, fingerprint

    def inspect_image(self, ref, revision):
        image, = json.loads(self.docker('image', 'inspect', ref))
        config = image['Config']
        labels = config.get('Labels') or {}
        require(labels.get('io.marketdatahub.auth') == 'embedded-v1', '镜像不支持内置管理员登录，已拒绝切换。')
        require(labels.get('org.opencontainers.image.revision') == revision
                and 'MDH_REVISION='+revision in config['Env'], '镜像提交号校验失败。')
        return image

    def running(self, revision, spec, pin):
        project, kind, source, admin, _ = spec
        expected = self.expected_mounts(kind, source, admin)
        ids = self.docker('compose', 'ps', '-q', *SERVICES).split()
        require(len(ids) == 3, '需要同时运行三个服务。')
        containers = json.loads(self.docker('container', 'inspect', *ids))
        seen, images = set(), set()
        for container in containers:
            labels = container['Config']['Labels']
            require(labels['com.docker.compose.project'] == project
                    and labels['com.docker.compose.project.working_dir'] == str(self.root)
                    and container['State']['Health']['Status'] == 'healthy', '服务不健康或不属于当前部署。')
            name = labels['com.docker.compose.service']
            mounts = {m['Destination']: (m['Type'], m.get('Name') if m['Type'] == 'volume' else m['Source'], m['RW'])
                      for m in container['Mounts'] if m['Type'] in ('volume', 'bind')}
            require(mounts == expected.get(name), '实际挂载与 Compose 配置不符。')
            seen.add(name)
            images.add(container['Image'])
        require(seen == set(SERVICES) and len(images) == 1, '服务或镜像不一致，请先人工核对。')
        image_id = images.pop()
        image = self.inspect_image(image_id, revision)
        if not pin:
            pin = next((d for d in image['RepoDigests'] if PIN.fullmatch(d)), None)
        require(pin and self.inspect_image(pin, revision)['Id'] == image_id, '无法确认运行镜像的固定摘要。')
        return pin

    def prepare(self, revision, pin):
        if pin:
            require(PIN.fullmatch(pin), '回退镜像无效。')
            try:
                self.inspect_image(pin, revision)
                return pin  # Rollback does not need the network while the image is local.
            except subprocess.CalledProcessError:
                pass
        ref = pin or releases.IMAGE+':sha-'+revision[:7]
        self.docker('pull', '--quiet', ref, timeout=480)
        image = self.inspect_image(ref, revision)
        digest = pin or next((d for d in image['RepoDigests'] if PIN.fullmatch(d)), None)
        require(digest and self.inspect_image(digest, revision)['Id'] == image['Id'], '镜像摘要校验失败。')
        return digest

    def switch(self, pin, revision, spec):
        text = override(pin)
        self.inspect_image(pin, revision)
        write_atomic(self.file, text)
        require(self.config(pin) == spec, '部署配置发生变化，已停止切换。')
        self.docker('compose', 'up', '-d', '--no-build', '--pull', 'never', '--wait',
                    '--wait-timeout', '240', *SERVICES, timeout=330)
        self.running(revision, spec, pin)


def initialize(root):
    require(not any(root.glob('*compose.override.y*ml')), '已有 Compose 覆盖文件，拒绝覆盖。')
    Compose(root).config(None, initial=True)
    folder = root/'.mdh-updater'
    folder.mkdir(mode=0o700)
    (folder/'run').mkdir()
    (folder/'run').chmod(0o755)
    write_atomic(folder/'token', secrets.token_urlsafe(32)+'\n')
    with (root/OVERRIDE).open('x') as output:
        output.write(override(None))
    spec = Compose(root).config(None)
    state = dict(pin=None, history=[], operation=None, pending=None, spec=spec)
    write_atomic(folder/'state.json', json.dumps(state))


class Controller:
    def __init__(self, root):
        self.compose = Compose(root)
        folder = root/'.mdh-updater'
        self.web_token = None
        self.token = (folder/'token').read_text().strip()
        require(re.fullmatch(r'[A-Za-z0-9_-]{43}', self.token), '部署机更新凭据格式错误。')
        self.path = folder/'state.json'
        self.state = json.loads(self.path.read_text())
        self.worker = None
        if (self.state['operation'] or {}).get('state') == 'running':
            self.record('failed', '上次更新中断，请在部署机检查。')

    def record(self, state, message, **changes):
        operation = dict(self.state['operation'], state=state, message=message)
        updated = dict(self.state, operation=operation, **changes)
        write_atomic(self.path, json.dumps(updated, ensure_ascii=False)+'\n')
        self.state = updated

    def approved_config(self):
        spec = self.compose.config(self.state['pin'])
        require(spec == tuple(self.state['spec']), '部署配置已更改，请先在主机核对并确认配置。')
        return spec

    def dispatch(self, request):
        # UnixStreamServer serializes requests. Docker work runs independently of both sockets.
        if request == {'action': 'status'}:
            data = self.state
            history = [dict(revision=item['revision'], version='sha-'+item['revision'][:7])
                       for item in data['history']]
            return 200, dict(enabled=not data['pending'] or data['operation']['state'] == 'running',
                             operation=data['operation'], history=history)
        if not isinstance(request, dict) or set(request) != {'action', 'token', 'current', 'revision'}:
            return 400, dict(error='更新请求不合法。')
        token, action = request['token'], request['action']
        if not isinstance(token, str) or not token.isascii() or not any(
                key and secrets.compare_digest(key, token) for key in (self.token, self.web_token)):
            return 403, dict(error='更新服务授权失败，请检查部署机配置。')
        current, target = request['current'], request['revision']
        if (action not in ('update', 'rollback') or current == target or
                not all(isinstance(v, str) and releases.REVISION.fullmatch(v) for v in (current, target))):
            return 400, dict(error='操作或提交号无效。')
        if self.state['pending'] or (self.worker and self.worker.is_alive()):
            return 409, dict(error='已有更新任务，请先检查任务状态。')
        previous = next((item for item in self.state['history'] if item['revision'] == target), None)
        if action == 'rollback' and not previous:
            return 409, dict(error='只能回退到此前部署过的版本。')
        operation = dict(id=secrets.token_hex(12), state='running', message='正在核对镜像和部署配置…')
        self.state = dict(self.state, operation=operation)
        self.worker = threading.Thread(target=self.deploy, args=(current, target,
                                       previous['pin'] if action == 'rollback' else None))
        self.worker.start()
        return 202, dict(operation=operation)

    def deploy(self, current, target, rollback_pin):
        try:
            if not rollback_pin:
                result = releases.check_fresh(current)
                require(result['status'] == 'available' and result['latest']['revision'] == target,
                        '无法确认目标是最新成功构建，请刷新重试。')
            compose, pin = self.compose, self.state['pin']
            spec = self.approved_config()
            old = compose.running(current, spec, pin)
            self.record('running', '正在获取并校验镜像，原服务继续运行。')
            new = compose.prepare(target, rollback_pin)
            require(compose.config(pin) == spec and compose.running(current, spec, old) == old,
                    '拉取期间部署发生变化，已取消操作。')
            pending = dict(old=old, new=new, revision=current, spec=spec)
            self.record('running', '正在重建三个服务，等待健康检查…', pending=pending)
            compose.switch(new, target, spec)
            history = self.state['history']
            if rollback_pin:
                history = history[next(i for i, item in enumerate(history) if item['revision'] == target)+1:]
            else:
                history = [dict(pin=old, revision=current)]+history[:2]
            message = '回退成功' if rollback_pin else '更新成功'
            self.record('success', message+'，三个服务均已通过健康检查。', pin=new, history=history, pending=None)
        except Exception as error:
            print(f'部署失败: {error}', file=sys.stderr, flush=True)
            if self.state['pending']:
                self.recover()
            else:
                self.record('failed', str(error) if isinstance(error, Refused) else '镜像或部署检查失败，未切换服务。')

    def recover(self):
        pending = self.state['pending']
        require(pending, '没有需要恢复的操作。')
        try:
            old, spec = pending['old'], tuple(pending['spec'])
            self.record('running', '切换未完成，正在恢复原镜像…')
            # Don't overwrite operator edits, even on recovery after a host reboot.
            text = self.compose.file.read_text()
            matches = [p for p in (old, pending['new'], self.state['pin']) if text == override(p)]
            require(matches and self.compose.config(matches[0]) == spec, '请先核对并恢复原部署配置。')
            self.compose.switch(old, pending['revision'], spec)
            self.record('restored', '切换失败，已恢复原镜像并通过健康检查。', pin=old, pending=None)
        except Exception as error:
            print(f'恢复失败: {error}', file=sys.stderr, flush=True)
            self.record('failed', '自动恢复未完成，请立即在部署机检查服务并手动恢复。')


class RequestHandler(socketserver.StreamRequestHandler):
    timeout = 2

    def handle(self):
        try:
            request = json.loads(self.rfile.readline(1024))
            code, body = self.server.controller.dispatch(request)
        except (ValueError, RecursionError):
            code, body = 400, dict(error='请求格式无效。')
        except OSError:
            return
        self.wfile.write(json.dumps(dict(code=code, body=body)).encode()+b'\n')


def serve(folder, controller):
    for path, mode, check_type in ((folder, 0o700, stat.S_ISDIR), (folder/'run', 0o755, stat.S_ISDIR),
                                   (folder/'token', 0o600, stat.S_ISREG)):
        info = path.lstat()
        require(check_type(info.st_mode) and info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == mode,
                f'请确认 {path} 属于部署用户且权限为 {mode:04o}。')
    controller.approved_config()
    path = folder/'run/control.sock'
    credential = folder/'run/web.token'
    if path.is_socket():
        path.unlink()
    with socketserver.UnixStreamServer(str(path), RequestHandler) as server:
        server.controller = controller
        try:
            controller.web_token = secrets.token_urlsafe(32)
            write_atomic(credential, controller.web_token+'\n')
            credential.chmod(0o444)
            path.chmod(0o666)
            server.serve_forever()
        finally:
            controller.web_token = None
            credential.unlink(missing_ok=True)
            path.unlink(missing_ok=True)
            if controller.worker:
                controller.worker.join()  # Keep the process lock until Docker has finished.


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['init', 'serve', 'recover', 'approve-config'])
    args = parser.parse_args()
    if args.command == 'init':
        initialize(ROOT)
        print('已生成 compose.override.yaml，请妥善保管 .mdh-updater/ 私有目录。')
        return
    folder = ROOT/'.mdh-updater'
    with (folder/'lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        controller = Controller(ROOT)
        if args.command == 'recover':
            controller.recover()
            require(not controller.state['pending'], '恢复未完成，请检查 Compose 和原镜像。')
        elif args.command == 'approve-config':
            require(not controller.state['pending'], '请先恢复中断的更新。')
            spec = controller.compose.config(controller.state['pin'])
            write_atomic(controller.path, json.dumps(dict(controller.state, spec=spec)))
            print('已确认当前 Compose 配置。')
        else:
            signal.signal(signal.SIGTERM, signal.default_int_handler)
            serve(folder, controller)


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        pass
    except (OSError, Refused, subprocess.SubprocessError) as error:
        sys.exit(str(error))
