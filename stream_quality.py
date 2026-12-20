"""Persist transport interruptions independently from exchange quote timestamps."""

import json


CHANNELS = ('futures:book', 'futures:market', 'spot:market', 'futures:klines')


def initialize(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS stream_interruptions(
            id INTEGER PRIMARY KEY, symbol TEXT NOT NULL, channel TEXT NOT NULL,
            started INTEGER NOT NULL, ended INTEGER, reason TEXT NOT NULL);
        CREATE UNIQUE INDEX IF NOT EXISTS stream_offline
            ON stream_interruptions(symbol,channel) WHERE ended IS NULL;
        CREATE TABLE IF NOT EXISTS stream_counts(
            symbol TEXT, kind TEXT, late INTEGER NOT NULL, rejected INTEGER NOT NULL,
            PRIMARY KEY(symbol,kind)) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS stream_watch(
            symbol TEXT PRIMARY KEY, since INTEGER NOT NULL, observed INTEGER NOT NULL) WITHOUT ROWID;
    ''')


def status(db, now):
    result = dict(open=0, late=0, rejected=0, recent=[])
    if db is None or not db.execute("SELECT 1 FROM sqlite_master WHERE name='stream_interruptions'").fetchone():
        return result
    result['late'], result['rejected'] = db.execute(
        'SELECT coalesce(sum(late),0),coalesce(sum(rejected),0) FROM stream_counts').fetchone()
    result['open'] = db.execute('SELECT count(*) FROM stream_interruptions WHERE ended IS NULL').fetchone()[0]
    # Seek the small partial index first and then the most recent closed rows.
    records = db.execute('''SELECT symbol,channel,started,ended,reason FROM stream_interruptions
                            WHERE ended IS NULL ORDER BY started DESC''').fetchall()
    records.extend(db.execute('''SELECT symbol,channel,started,ended,reason FROM stream_interruptions
                                  WHERE ended IS NOT NULL ORDER BY id DESC LIMIT 40'''))
    result['recent'] = [dict(symbol=s, channel=ch, start=start, end=end, reason=reason)
                        for s, ch, start, end, reason in records]
    return result


def count(db, symbol, kind, *, rejected=False):
    db.execute('''INSERT INTO stream_counts VALUES(?,?,?,?) ON CONFLICT(symbol,kind) DO UPDATE SET
                  late=late+excluded.late, rejected=rejected+excluded.rejected''',
               (symbol, kind, int(not rejected), int(rejected)))


def _down(db, symbol, channel, stamp, reason):
    db.execute('''INSERT OR IGNORE INTO stream_interruptions(symbol,channel,started,reason)
                  VALUES(?,?,?,?)''', (symbol, channel, stamp, reason))


def reconcile(db, symbols, now, *, restarting=False):
    """Save a coarse supervisor heartbeat, including an empty watchlist."""
    previous = dict(db.execute('SELECT symbol,observed FROM stream_watch'))
    for symbol, observed in previous.items():
        if symbol not in symbols:
            db.execute('DELETE FROM stream_watch WHERE symbol=?', (symbol,))
            db.execute('''UPDATE stream_interruptions SET ended=max(started,?), reason=reason||'（取消关注）'
                          WHERE symbol=? AND ended IS NULL''', (now, symbol))
        elif restarting:
            for channel in CHANNELS:
                _down(db, symbol, channel, min(now, observed), '采集进程重启 · 中断起点估计')
    db.executemany('''INSERT INTO stream_watch VALUES(?,?,?) ON CONFLICT(symbol) DO UPDATE SET
                      observed=excluded.observed''', ((s, now, now) for s in symbols))


def link(db, data, now):
    channel, up, stamp = data['channel'], data['up'], data['time']
    if channel not in CHANNELS or type(up) is not bool or type(stamp) is not int or not 0 < stamp <= now+5000:
        raise ValueError('invalid stream state')
    watched = dict(db.execute('SELECT symbol,since FROM stream_watch'))
    for symbol in data['symbols']:
        if symbol not in watched or stamp < watched[symbol]:
            continue  # A retiring connection can still have buffered messages.
        if up:
            db.execute('''UPDATE stream_interruptions SET ended=max(started,?)
                          WHERE symbol=? AND channel=? AND ended IS NULL''', (stamp, symbol, channel))
        else:
            _down(db, symbol, channel, stamp, '连接中断 · 不代表该时段已补齐')


def trade(db, symbol, kind, trade_id, stamp):
    """An observed jump is evidence to inspect, not a proven missing volume."""
    if type(trade_id) is not int or trade_id < 0:
        return True
    previous = db.execute('''SELECT updated,payload FROM latest WHERE symbol=? AND name=? AND updated<=?
        AND updated>=coalesce((SELECT since FROM stream_watch WHERE symbol=?),0)''',
                          (symbol, kind, stamp, symbol)).fetchone()
    if not previous:
        return True
    prior_id = json.loads(previous[1]).get('id')
    if type(prior_id) is int and previous[0] == stamp and trade_id <= prior_id:
        return False
    if type(prior_id) is int and trade_id > prior_id+1:
        channel = 'spot:aggTrade' if kind.startswith('spot_') else 'futures:aggTrade'
        reason = f'成交序号跳跃 {prior_id+1}–{trade_id-1} · 待核实'
        db.execute('''INSERT INTO stream_interruptions(symbol,channel,started,ended,reason)
                      VALUES(?,?,?,?,?)''', (symbol, channel, previous[0], stamp, reason))
    return True
