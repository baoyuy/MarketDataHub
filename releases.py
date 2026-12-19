"""Discover the official main-branch images already published by container.yml."""

import json
import os
import re
import threading
import time
from copy import deepcopy
from http.client import HTTPException, HTTPSConnection


REPO = 'baoyuy/MarketDataHub'
IMAGE = 'ghcr.io/'+REPO.lower()
REVISION = re.compile(r'[0-9a-f]{40}')
TAG = re.compile(r'v(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}')
RUNS = 'actions/workflows/container.yml/runs?branch=main&status=success&per_page=20'
MAX_BYTES = 2*1024*1024
_lock = threading.Lock()
_cache = None


def current():
    revision = os.environ.get('MDH_REVISION', '')
    if not REVISION.fullmatch(revision):
        return dict(revision=None, version='本地构建')
    tag = os.environ.get('MDH_VERSION', '')
    return dict(revision=revision, version=tag if TAG.fullmatch(tag) else 'sha-'+revision[:7])


def _github(path):
    # Do not follow repository redirects or use URLs supplied in API responses.
    connection = HTTPSConnection('api.github.com', timeout=4)
    try:
        connection.request('GET', f'/repos/{REPO}/{path}', headers={
            'Accept': 'application/vnd.github+json', 'User-Agent': 'MarketDataHub'})
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError('unexpected GitHub status')
        body = response.read(MAX_BYTES+1)
        if len(body) > MAX_BYTES:
            raise ValueError('oversized GitHub response')
        return json.loads(body)
    finally:
        connection.close()


def _published(run):
    return (isinstance(run, dict) and run.get('head_branch') == 'main'
            and run.get('event') in ('push', 'workflow_dispatch')
            and run.get('path') == '.github/workflows/container.yml'
            and run.get('status') == 'completed' and run.get('conclusion') == 'success'
            and all(isinstance(run.get(key), dict) and run[key].get('full_name') == REPO
                    for key in ('repository', 'head_repository'))
            and all(type(run.get(key)) is int and run[key] > 0 for key in ('id', 'run_number'))
            and isinstance(run.get('head_sha'), str) and REVISION.fullmatch(run['head_sha']))


def check_fresh(current_revision):
    """Revalidate on the host before deploying, independent of the dashboard cache."""
    try:
        runs = _github(RUNS)['workflow_runs']
        run = max(filter(_published, runs), key=lambda item: item['run_number'])
        revision = run['head_sha']
        latest = dict(revision=revision, version='sha-'+revision[:7],
                      url=f"https://github.com/{REPO}/actions/runs/{run['id']}")
        if not current_revision or not REVISION.fullmatch(current_revision):
            return dict(status='local', latest=latest, warning=None)
        if current_revision == revision:
            return dict(status='current', latest=latest, warning=None)
        # Run order alone can't rule out a force-push or an image still being published.
        comparison = _github(f'compare/{current_revision}...{revision}?per_page=1')
        if comparison['status'] != 'ahead' or comparison['merge_base_commit']['sha'] != current_revision:
            return dict(status='unknown', latest=None, warning='无法确认新版本在当前版本之后，已暂停更新。')
        return dict(status='available', latest=latest, warning=None)
    except (OSError, HTTPException, ValueError, TypeError, KeyError, RecursionError):
        return dict(status='unknown', latest=None, warning='暂时无法确认 GitHub 镜像发布状态，请稍后重试。')


def check(current_revision, force=False):
    """Share one lookup across web clients; limit refreshes even after API failures."""
    global _cache
    with _lock:
        if _cache and _cache[0] == current_revision:
            _, checked, result = _cache
            ttl = 120 if force or result['status'] == 'unknown' else 600
            if time.monotonic()-checked < ttl:
                return deepcopy(result)
        result = check_fresh(current_revision)
        _cache = (current_revision, time.monotonic(), result)
        return deepcopy(result)
