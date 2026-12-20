"""Bounded, read-only historical queries and exports for the dashboard."""

import csv
import hashlib
import io
import json
import re
from datetime import date

import archive
from compaction import COLUMNS, Part
from storage import DAY, MARKET_SYMBOL, WIDTH, event_day, frame_start


BAR_LIMIT = 2048
EVENT_LIMIT = 512
PART_LIMIT = 96
READ_BUDGET = 24 * 1024**2
EVENT_BUDGET = 2 * 1024**2
BAR_FIELDS = ('openMs', 'open', 'high', 'low', 'close', 'volume', 'closeMs', 'quoteVolume',
              'trades', 'takerBuyVolume', 'takerBuyQuoteVolume')
INTEGER_FIELDS = ('openMs', 'closeMs', 'trades')
EPOCH = date(1970, 1, 1)


def _midnight(text):
    try:
        if re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', text):
            return (date.fromisoformat(text) - EPOCH).days * DAY
    except ValueError:
        pass
    raise ValueError('日期格式应为 YYYY-MM-DD。')


def _number(value):
    if not re.fullmatch('[0-9]{1,19}', value) or int(value) > 2**63 - 1:
        raise ValueError('分页位置无效，请重新查询。')
    return int(value)


def _release(db):
    # The HTTP handler supplies a dedicated read-only connection with BEGIN.
    # Release that WAL snapshot before doing any file I/O or serialisation.
    if db.in_transaction and db.execute('PRAGMA query_only').fetchone()[0]:
        db.rollback()


def _options(db, day):
    symbols, kinds = set(), {'spot': [], 'futures': []}
    if db is not None:
        symbols.update(row[0] for row in db.execute("SELECT symbol FROM latest WHERE name='ticker'"))
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='archive_counts'").fetchone():
            symbols.update(row[0] for row in db.execute('SELECT symbol FROM archive_symbols WHERE rows>0'))
            for market, kind in db.execute('SELECT market,kind FROM archive_counts WHERE day=?', (day,)):
                if market in kinds:
                    kinds[market].append(kind)
    return dict(symbols=sorted(s for s in symbols if MARKET_SYMBOL.fullmatch(s)), kinds=kinds)


def _bars(db, symbol, frame, start, cursor, until):
    if cursor >= until:
        return [], None
    selected = db.execute('''SELECT opened,payload FROM candles
        WHERE symbol=? AND frame=? AND opened>=? AND opened<? ORDER BY opened LIMIT ?''',
        (symbol, frame, max(start, cursor+1), until, BAR_LIMIT+1)).fetchall()
    _release(db)
    rows = []
    for opened, payload in selected[:BAR_LIMIT]:
        bar = json.loads(payload)
        if len(bar) < len(BAR_FIELDS) or bar[0] != opened:
            raise ValueError('历史 K 线字段不完整。')
        rows.append({key: int(value) if key in INTEGER_FIELDS else str(value)
                     for key, value in zip(BAR_FIELDS, bar)})
    return rows, selected[BAR_LIMIT-1][0] if len(selected) > BAR_LIMIT else None


def _arrow():
    try:
        return archive._arrow()
    except RuntimeError as error:
        raise ValueError('当前环境缺少 PyArrow，请使用官方 Docker 镜像读取或导出 Parquet。') from error


def _parts(db, group, cursor, until):
    # The primary key orders canonical paths by partition, then by first ID.
    # A compaction between pages may have merged the cursor into a larger part.
    prefix = archive.part_path(group, 1, 1).rsplit('-', 2)[0] + '-'
    lower, upper = prefix, prefix+'~'
    if until is None:
        last = db.execute('''SELECT last_id FROM archive_parts WHERE path BETWEEN ? AND ?
                             ORDER BY path DESC LIMIT 1''', (lower, upper)).fetchone()
        until = last[0] if last else 0
    if cursor:
        previous = db.execute('''SELECT path FROM archive_parts WHERE path BETWEEN ? AND ?
                                 ORDER BY path DESC LIMIT 1''', (lower, f'{prefix}{cursor:020d}~')).fetchone()
        if previous:
            lower = previous[0]
    selected = db.execute(f'''SELECT {COLUMNS} FROM archive_parts WHERE path BETWEEN ? AND ?
        AND last_id>? AND first_id<=? ORDER BY path LIMIT ?''', (lower, upper, cursor, until, PART_LIMIT+1)).fetchall()
    _release(db)
    return [Part(*row) for row in selected], until


def _events(db, root, symbol, group, cursor, until):
    parts, until = _parts(db, group, cursor, until)
    if not parts:
        return [], None, until
    pa, pq = _arrow()
    import pyarrow.compute as pc

    rows = []
    size = bytes_read = 0
    try:
        for i, part in enumerate(parts):
            if part.group != group or part.size <= 0 or part.size > READ_BUDGET:
                raise ValueError
            if i == PART_LIMIT or bytes_read + part.size > READ_BUDGET:
                # Sparse queries can return zero matches and still have a next page.
                return rows, parts[i-1].last, until
            bytes_read += part.size
            # Check the catalog digest, reject symlinks, and decode one batch at a
            # time. Never glob a directory containing both old and merged files.
            with pq.ParquetFile(pa.BufferReader(part.checked_bytes(root)), page_checksum_verification=True) as reader:
                if reader.metadata.num_rows != part.rows or not reader.schema_arrow.equals(archive.schema()):
                    raise ValueError
                for batch in reader.iter_batches(batch_size=1024, use_threads=False):
                    ids = batch.column('id')
                    mask = pc.and_(pc.greater(ids, cursor), pc.less_equal(ids, until))
                    matches = batch.filter(pc.and_(mask, pc.equal(batch.column('symbol'), symbol)))
                    for row in matches.slice(0, EVENT_LIMIT+1-len(rows)).to_pylist():
                        if (row['day'], row['market'], row['kind']) != group or not part.first <= row['id'] <= part.last:
                            raise ValueError
                        size += len(row['payload'].encode())
                        if len(rows) == EVENT_LIMIT or size > EVENT_BUDGET:
                            if not rows:
                                raise ValueError
                            return rows, rows[-1]['id'], until
                        rows.append(row)
    except (OSError, ValueError, TypeError, pa.ArrowException) as error:
        raise ValueError('归档分片已变动或校验失败，请重试；持续失败请检查归档状态。') from error
    return rows, None, until


def _csv_cell(value):
    # Escape spreadsheet formula prefixes; Parquet always preserves the original.
    if isinstance(value, str) and value.lstrip().startswith(('=', '+', '-', '@')):
        return "'"+value
    return value


def _download(page, fmt):
    rows = page['rows']
    if not rows:
        raise ValueError('当前页没有可导出的记录。')
    events = page['source'] == 'events'
    category = page['kind'].replace(':', '_') if events else page['frame']
    name = f"{page['symbol']}-{page['market']}-{category}-{page['start']}-{page['cursor']}.{fmt}"
    fields = archive.FIELDS if events else BAR_FIELDS
    if fmt == 'csv':
        out = io.StringIO(newline='')
        writer = csv.writer(out)
        writer.writerow(fields)
        writer.writerows([_csv_cell(row[key]) for key in fields] for row in rows)
        return name, 'text/csv; charset=utf-8', out.getvalue().encode('utf-8-sig')
    pa, pq = _arrow()
    schema = archive.schema() if events else pa.schema([
        (key, pa.int64() if key in INTEGER_FIELDS else pa.string()) for key in fields])
    out = io.BytesIO()
    pq.write_table(pa.Table.from_pylist(rows, schema=schema), out, compression='zstd', write_page_checksum=True)
    return name, 'application/vnd.apache.parquet', out.getvalue()


def query(db, data, params, now):
    """Return one page or its download. UTC dates use open time for bars and event time for raw data."""
    valid = {'symbol', 'market', 'source', 'frame', 'kind', 'start', 'end', 'cursor', 'until', 'format', 'snapshot'}
    if set(params)-valid or not all(isinstance(v, str) and 0 < len(v) <= 64 for v in params.values()):
        raise ValueError('历史查询参数无效。')
    first = params.get('start', event_day(now))
    last = params.get('end', first)
    start, end = _midnight(first), _midnight(last)+DAY
    if not 0 <= start < end or end-start > 366*DAY:
        raise ValueError('请选择连续 1 至 366 个 UTC 日期。')
    source = params.get('source', 'candles')
    if source == 'options':
        return _options(db, first)
    if db is None:
        raise ValueError('未挂载历史数据库，快照模式下请在行情总览查看 K 线。')
    symbol = params.get('symbol', '')
    if not MARKET_SYMBOL.fullmatch(symbol):
        raise ValueError('请输入完整 USDT 交易对，例如 BTCUSDT。')
    market, fmt = params.get('market', 'futures'), params.get('format', 'json')
    if market not in ('futures', 'spot') or fmt not in ('json', 'csv', 'parquet'):
        raise ValueError('不支持该市场或导出格式。')
    cursor = _number(params.get('cursor', '0'))
    until = _number(params['until']) if 'until' in params else None
    page = dict(symbol=symbol, market=market, source=source, start=first, end=last, cursor=cursor)
    if source == 'candles':
        frame = params.get('frame', '5m')
        if frame not in WIDTH or market == 'spot' and frame not in ('1m', '5m'):
            raise ValueError('不支持该 K 线周期。')
        key = 'spot_'+frame if market == 'spot' else frame
        until = min(end, until if until is not None else end, frame_start(frame, now))
        rows, more = _bars(db, symbol, key, start, cursor, until)
        gaps = sum(max(0, (b['openMs']-a['openMs'])//WIDTH[frame]-1) for a, b in zip(rows, rows[1:]))
        page.update(frame=frame, limit=BAR_LIMIT, gaps=gaps)
    elif source == 'events':
        kind = params.get('kind', 'aggTrade')
        if first != last or not re.fullmatch(r'[a-zA-Z0-9:_-]{1,48}', kind):
            raise ValueError('原始事件每次请查询一个 UTC 日期和一种事件。')
        rows, more, until = _events(db, data, symbol, (first, market, kind), cursor, until)
        page.update(kind=kind, limit=EVENT_LIMIT)
    else:
        raise ValueError('不支持该历史数据来源。')
    # REST can revise an older bar or compaction may change how many matching
    # rows fit in the scan budget. Do not silently download a different page.
    snapshot = hashlib.sha256(json.dumps(rows, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()
    if 'snapshot' in params and params['snapshot'] != snapshot:
        raise ValueError('这批数据已更新，请重新查询后再下载。')
    page.update(rows=rows, next=more, until=until, snapshot=snapshot)
    return page if fmt == 'json' else _download(page, fmt)
