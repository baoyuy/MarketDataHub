"""Discover the official main-branch images already published by container.yml."""

import json
import os
import re
import stat
import threading
import time
from copy import deepcopy
from http.client import HTTPException, HTTPSConnection

from atomic_file import write_atomic


REPO = 'baoyuy/MarketDataHub'
IMAGE = 'ghcr.io/'+REPO.lower()
REVISION = re.compile(r'[0-9a-f]{40}')
TAG = re.compile(r'v(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}')
RUNS = 'actions/workflows/container.yml/runs?branch=main&status=success&per_page=20'
MAX_BYTES = 2*1024*1024
REFRESH = 120
CACHE_TTL = 600
NOTES_TTL = 3600
LIMIT_WARNING = 'GitHub API 已限流，暂时无法确认镜像发布状态。'
LOOKUP_ERRORS = (OSError, HTTPException, ValueError, TypeError, KeyError, RecursionError)
_lock = threading.Lock()
_cache = None


def current():
    revision = os.environ.get('MDH_REVISION', '')
    if not REVISION.fullmatch(revision):
        return dict(revision=None, version='本地构建')
    tag = os.environ.get('MDH_VERSION', '')
    return dict(revision=revision, version=tag if TAG.fullmatch(tag) else 'sha-'+revision[:7])


class RateLimited(HTTPException):
    def __init__(self, response):
        def seconds(key):
            value = response.getheader(key)
            return int(value) if isinstance(value, str) and re.fullmatch(r'[0-9]{1,12}', value) else 0

        now = int(time.time())
        delay = seconds('Retry-After')
        remaining = response.getheader('X-RateLimit-Remaining')
        if remaining == '0' or (not delay and remaining is None):
            delay = max(delay, seconds('X-RateLimit-Reset')-now)
        delay = max(REFRESH, delay)
        self.retry_at = (now+min(3600, delay))*1000


def _github(path, timeout=4):
    # Do not follow repository redirects or use URLs supplied in API responses.
    connection = HTTPSConnection('api.github.com', timeout=timeout)
    try:
        connection.request('GET', f'/repos/{REPO}/{path}', headers={
            'Accept': 'application/vnd.github+json', 'User-Agent': 'MarketDataHub'})
        response = connection.getresponse()
        # A secondary limit can be a 403 without Retry-After or an exhausted primary quota.
        if response.status == 429 or (response.status == 403 and (
                response.getheader('X-RateLimit-Remaining') == '0'
                or isinstance(response.getheader('Retry-After'), str)
                or b'rate limit' in response.read(8192).lower())):
            raise RateLimited(response)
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
    except RateLimited as error:
        return dict(status='unknown', latest=None, warning=LIMIT_WARNING, retryAt=error.retry_at)
    except (OSError, HTTPException):
        return dict(status='unknown', latest=None, warning='无法连接 GitHub API，请检查网络后重试。')
    except (ValueError, TypeError, KeyError, RecursionError):
        return dict(status='unknown', latest=None, warning='暂时无法确认 GitHub 镜像发布状态，请稍后重试。')


def _release(latest):
    """Optional display metadata only. Never use target_commitish (often a branch) as proof."""
    item = _github('releases/latest', timeout=1.5)
    if not isinstance(item, dict) or item.get('draft') is not False or item.get('prerelease') is not False:
        return
    tag = item.get('tag_name')
    if not isinstance(tag, str) or len(tag) > 40 or not TAG.fullmatch(tag):
        return
    tags = _github('tags?per_page=30', timeout=1.5)
    if not isinstance(tags, list) or not any(
            isinstance(t, dict) and t.get('name') == tag and isinstance(t.get('commit'), dict)
            and t['commit'].get('sha') == latest['revision'] for t in tags):
        return
    latest['release'] = _notes(tag, item.get('body'))


def _notes(tag, body):
    # Keep plain text line breaks but drop malformed surrogates and direction overrides.
    notes = body.strip() if isinstance(body, str) else ''
    notes = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u202a-\u202e\u2066-\u2069\ud800-\udfff]', '', notes)
    return dict(version=tag, url=f'https://github.com/{REPO}/releases/tag/{tag}',
                notes=notes if len(notes) <= 500 else notes[:499]+'…')


def _display(path, now):
    """Untrusted hint only. Never restore a status, installation target, or URL."""
    if not path:
        return {}
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return {}
            item = json.loads(stream.read(8193))
        if not isinstance(item, dict):
            return {}
        result = {}
        retry = item.get('retryAt')
        if type(retry) is int and now < retry <= now+3600_000:
            result['retryAt'] = retry
        stamp, sha = item.get('checkedAt'), item.get('revision')
        if (type(stamp) is int and 0 <= now-stamp <= 7*86400000
                and isinstance(sha, str) and REVISION.fullmatch(sha)):
            result.update(checkedAt=stamp, revision=sha)
            tag, saved = item.get('tag'), item.get('notesAt')
            if (type(saved) is int and 0 <= now-saved < NOTES_TTL*1000 and isinstance(tag, str)
                    and len(tag) <= 40 and TAG.fullmatch(tag)):
                result.update(tag=tag, notesAt=saved, notes=_notes(tag, item.get('notes'))['notes'])
        return result
    except (OSError, ValueError, TypeError, RecursionError):
        return {}


def _hint(info):
    if 'revision' in info:
        return dict(version=info.get('tag') or 'sha-'+info['revision'][:7], checkedAt=info['checkedAt'])


def check(current_revision, force=False, *, display_path=None):
    """Share one lookup across web clients; limit refreshes even after API failures."""
    global _cache
    with _lock:
        key = current_revision, display_path
        if _cache and _cache[0] == key:
            _, checked, result, retry = _cache
            age = time.monotonic()-checked
            # A long cooldown on optional metadata must not prolong an old update offer.
            if CACHE_TTL <= age < retry and result['status'] == 'available':
                return dict(status='unknown', latest=None, warning=LIMIT_WARNING, retryAt=result['retryAt'])
            if age < (retry or (REFRESH if force else CACHE_TTL)):
                copy = deepcopy(result)
                if display_path:
                    copy['cached'] = True
                return copy
        now_ms = int(time.time()*1000)
        info = _display(display_path, now_ms)
        if 'retryAt' in info:
            return dict(status='unknown', latest=None, warning=LIMIT_WARNING, retryAt=info['retryAt'],
                        lastSeen=_hint(info), cached=True)
        result = check_fresh(current_revision)
        latest = result['latest']
        if latest:
            if info.get('revision') != latest['revision']:
                info = dict(revision=latest['revision'])
            info['checkedAt'] = int(time.time()*1000)
            if display_path:
                result.update(checkedAt=info['checkedAt'], cached=False)
        elif display_path:
            result['lastSeen'] = _hint(info)
        if result['status'] == 'available':
            try:
                if 'tag' in info:
                    latest['release'] = _notes(info['tag'], info['notes'])
                    result['notesCached'] = True
                else:
                    _release(latest)
                    if 'release' in latest:
                        info.update(tag=latest['release']['version'], notes=latest['release']['notes'],
                                    notesAt=info['checkedAt'])
            except RateLimited as error:
                result.update(retryAt=error.retry_at, releaseWarning='GitHub API 已限流，发布说明暂不可用。')
            except LOOKUP_ERRORS:
                pass  # Release metadata is not required to install an approved SHA.
        now = int(time.time())
        if display_path and (latest or result.get('retryAt')):
            if result.get('retryAt'):
                info['retryAt'] = result['retryAt']
            try:
                write_atomic(display_path, json.dumps(info, ensure_ascii=False))
            except OSError:
                pass  # An unavailable display cache must not gate the host verifier.
        if result['status'] == 'unknown':
            result.setdefault('retryAt', (now+REFRESH)*1000)
        retry = max(REFRESH, result['retryAt']//1000-now) if 'retryAt' in result else 0
        _cache = (key, time.monotonic(), result, retry)
        return deepcopy(result)
