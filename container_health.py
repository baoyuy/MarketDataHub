"""Container health checks without external dependencies."""

import json
import sys
import sqlite3
import urllib.request

from storage import DATA, database, get, now_ms


def collector():
    db = database()
    try:
        flow = get(db, '', 'collector', now_ms(), 30_000).get('ingest', {})
        if flow.get('blocked') or flow.get('stalled'):
            raise ValueError('stream heartbeat or commit overdue')
        archive = get(db, '', 'archive', now_ms(), 30_000)
        if archive.get('error'):
            raise ValueError('archive worker failed: '+archive['error'])
    finally:
        db.close()


def verifier():
    status = json.loads((DATA/'verification.json').read_bytes())
    if not -5_000 <= now_ms()-status['time'] < 90_000:
        raise ValueError('verifier heartbeat is stale')


def web():
    with urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=2) as response:
        if response.status != 200:
            raise ValueError('web health check failed')


if __name__ == '__main__':
    checks = {'collector': collector, 'verifier': verifier, 'web': web}
    try:
        checks[sys.argv[1]]()
    except (KeyError, IndexError, OSError, ValueError, TypeError, sqlite3.Error) as error:
        sys.exit(str(error))
