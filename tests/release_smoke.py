"""Isolated release gate. No production mounts, credentials, ports or services."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory


REPO = 'ghcr.io/baoyuy/marketdatahub'
BASE = REPO+'@sha256:4b13a25a9f86b1cdfb78e44e769e93b59e919bb1db374d0257f354daabaf7ede'  # v2.1.0


def probe(stage):
    import archive
    import compaction
    import storage
    import web
    from threading import Thread
    from urllib.request import urlopen

    root = storage.DATA
    assert str(root) == '/fixture/data'
    db = storage.database(initialize=True)
    t, symbol = 1735689600000, 'MDHFIXTUREUSDT'
    bar = [t,'100','110','90','99','3',t+59999,'300',4,'2','200','0']
    if stage == 'seed':
        with db:
            storage.add_watch(db, symbol, t)
            storage.save_bars(db, symbol, '1m', [bar], t+60000)
            storage.sample(db, symbol, 'openInterestHist', t, {'sumOpenInterest':'100'})
        assert archive.archive_once(db,root,limit=1) == 1
    assert symbol in storage.watchlist(db, t+60000)
    assert db.execute('PRAGMA integrity_check').fetchone() == ('ok',)
    expected = {'seed':'99','upgrade':'99','rollback':'101','again':'102'}[stage]
    assert storage.bars_from(db, symbol, '1m', t, t+60000)[0][4] == expected
    if stage == 'upgrade':
        import ai_reports
        drafts = ai_reports.Drafts()
        main = dict(direction='震荡',confidence=50,lower=98,upper=102,dueMs=t+3600000)
        snapshot = dict(asOf=t,symbol=symbol,levels=[],analysis={},quality={},evidence={},
                        forecast=dict(snapshotMs=t,symbol=symbol,price=100,horizons={'1h':main}))
        ref = drafts.issue('snapshot',snapshot,t)
        with db:
            storage.put(db,'','clock',t,dict(offset=0))
            storage.put(db,'','collector',t,dict(ingest={}))
        receipt = ai_reports.publish(db,drafts,dict(snapshotId=ref,backtestId=None,author='本地规则',
                                     **{field:'smoke' for field in ai_reports.TEXT}),t)
        assert not receipt['duplicate']
    if stage in ('rollback','again'):
        assert db.execute('SELECT symbol,next_check FROM ai_reports JOIN ai_queue ON id=report').fetchall() == [
            (symbol,t+3600000)]
    if stage in ('upgrade','rollback'):
        bar[4] = '101' if stage == 'upgrade' else '102'
        with db:
            storage.save_bars(db, symbol, '1m', [bar], t+60000)
            storage.sample(db,symbol,'openInterestHist',t,{'sumOpenInterest':bar[4]})
    if stage == 'again':
        assert archive.archive_once(db,root) == 5
        assert compaction.verify(root)['archivedRows'] == 6
        assert db.execute('SELECT count(*) FROM candle_revisions WHERE previous IS NOT NULL').fetchone() == (2,)
        import collector, verifier  # Verify transitive imports in the published runtime.
        import ai_reports
        def fixture_close(pair,frame,start,end):
            assert (pair,frame,start,end) == (symbol,'5m',t+3300000,t+3600000)
            return [[start,100,110,90,100,3,end-1,300,4,2,200,0]]
        assert ai_reports.verify(db,t+4500000,fixture_close) == 1
        assert ai_reports.read(db,'evaluation',{},t+4500000)['correct'] == 1
        import lens, market_timeline, tape
        args = {'symbol':symbol,'at':str(t+60000)}
        assert len(lens.query(db,root,args,t+60000,timeline=market_timeline.build)['timeline']['points']) == 288
        assert tape.query(db,root,args,t+60000)['at'] == t+60000
        assert all((Path('/app/web')/asset).is_file() for asset in web.STATIC)
        with web.DashboardServer(('127.0.0.1',0),root,Path('/app/web'),admin_dir=Path('/tmp/admin')) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with urlopen(f'http://127.0.0.1:{server.server_port}/healthz',timeout=5) as reply:
                    assert json.load(reply)['status']=='ok'
            finally:
                server.shutdown()
                thread.join(5)
    db.close()
    print('release smoke:',stage,'ok',flush=True)


def rehearse(image, baseline):
    with TemporaryDirectory(prefix='mdh-release-') as directory:
        for stage, ref in [('seed',baseline), ('upgrade',image), ('rollback',baseline), ('again',image)]:
            subprocess.run(['docker','run','--rm','--pull','never','--network','none','--read-only',
                            '--user',f'{os.getuid()}:{os.getgid()}','--tmpfs','/tmp:size=32m,mode=1777',
                            '--mount',f'type=bind,src={directory},dst=/fixture',
                            '--mount',f'type=bind,src={Path(__file__).resolve()},dst=/smoke.py,readonly',
                            '-e','PYTHONPATH=/app','-e','MDH_DATA_DIR=/fixture/data','-e','SQLITE_TMPDIR=/tmp',
                            ref,'python3','-B','/smoke.py','--probe',stage],timeout=60,check=True)


def published():
    revision = os.environ['GITHUB_SHA']
    version = os.environ.get('IMAGE_VERSION','')
    assert re.fullmatch('[0-9a-f]{40}',revision)
    if os.environ['GITHUB_REF_TYPE'] == 'tag':
        assert version == os.environ['GITHUB_REF_NAME'] and re.fullmatch(r'v\d+\.\d+\.\d+',version)
        tag = version
    else:
        tag = 'sha-'+revision[:7]
    image = REPO+':'+tag
    # Use a new client configuration, never the registry login from the build.
    with TemporaryDirectory(prefix='mdh-anonymous-') as config:
        for ref in (BASE,image):
            subprocess.run(['docker','--config',config,'pull','--quiet',ref],timeout=180,check=True)
        raw = subprocess.check_output(['docker','--config',config,'manifest','inspect',image],timeout=60)
        platforms = {m['platform']['architecture'] for m in json.loads(raw)['manifests'] if m['platform']['os']=='linux'}
        assert {'arm64','amd64'} <= platforms
    info = json.loads(subprocess.check_output(['docker','image','inspect',image]))[0]['Config']
    assert info['Labels']['org.opencontainers.image.revision'] == revision
    assert info['Labels']['io.marketdatahub.auth'] == 'embedded-v1'
    assert 'MDH_REVISION='+revision in info['Env'] and 'MDH_VERSION='+version in info['Env']
    rehearse(image,BASE)


if __name__ == '__main__':
    if sys.argv[1:] == ['--published']:
        published()
    elif len(sys.argv) == 3 and sys.argv[1] == '--probe':
        probe(sys.argv[2])
    elif len(sys.argv) == 3:
        rehearse(*sys.argv[1:])
    else:
        sys.exit('Usage: release_smoke.py NEW_IMAGE BASE_IMAGE | --published')
