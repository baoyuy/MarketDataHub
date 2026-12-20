"""Bounded, read-only historical queries and exports for the dashboard."""

import csv
import hashlib
import io
import json
import re
import zipfile
from datetime import date

import archive
from compaction import COLUMNS, Part
from storage import DAY, MARKET_SYMBOL, WIDTH, event_day, frame_start


BAR_LIMIT = 2048
EVENT_LIMIT = 512
PART_LIMIT = 96
READ_BUDGET = 24 * 1024**2
EVENT_BUDGET = 2 * 1024**2
BUNDLE_LIMIT = 8
BUNDLE_BUDGET = 24 * 1024**2
WINDOW_LIMIT = 4096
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


def _windows(db, symbol, market, frame, first, stop, width):
    """Disjoint ranges of whole observed candles, including Monday-aligned weeks."""
    if first >= stop or not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='coverage_windows'").fetchone():
        return [], False
    windows = []
    for a, b in db.execute('''SELECT start,end FROM coverage_windows WHERE symbol=? AND market=?
            AND start<? ORDER BY start DESC LIMIT ?''', (symbol, market, stop, WINDOW_LIMIT+1)):
        if b is None or b > first:
            windows.append((a, b))
        if a <= first:  # Observation periods are sequential, with at most one open window.
            break
    if len(windows) > WINDOW_LIMIT:
        return [], True  # Never certify a truncated subset of the observation history.
    ranges = []
    for a, b in reversed(windows):
        left = max(first, frame_start(frame, a+width-1))
        right = stop if b is None else min(stop, frame_start(frame, b))
        if left >= right:
            continue
        if ranges and left <= ranges[-1][1]:
            ranges[-1] = (ranges[-1][0], max(right, ranges[-1][1]))
        else:
            ranges.append((left, right))
    return ranges, False


def _coverage(db, symbol, market, frame, key, start, end, until):
    """Whole query, not just the returned batch. Empty slots need not be missed data."""
    width = WIDTH[frame]
    first = frame_start(frame, start+width-1)
    closed = len(range(first, until, width))
    # Query dates select *opens*. A week opening on the final day can close later.
    stop = first+closed*width
    ranges, limited = _windows(db, symbol, market, frame, first, stop, width)
    present = expected = covered = 0
    head = tail = None
    cursor = first
    # Scan each key at most once, in disjoint primary-key ranges. No payloads,
    # per-minute Python objects or large joins, even for 366 days at 1m.
    for left, right in ranges+[(stop, stop)]:
        expected += (right-left)//width
        for a, b, observed in ((cursor, left, False), (left, right, True)):
            if a >= b:
                continue
            count, lo, hi = db.execute('''SELECT count(*),min(opened),max(opened) FROM candles
                WHERE symbol=? AND frame=? AND opened>=? AND opened<? AND (opened-?) % ?=0''',
                (symbol, key, a, b, first, width)).fetchone()
            if count:
                if head is None:
                    head = (lo-first)//width
                tail = (stop-hi)//width-1
                present += count
                if observed:
                    covered += count
        cursor = right
    return dict(closed=closed, present=present, gaps=closed-present, leadingGaps=head, trailingGaps=tail,
                expected=expected or None, covered=covered if expected else None,
                missing=expected-covered if expected else None, unknown=closed-expected,
                afterCutoff=len(range(first, end, width))-closed, windowsLimited=limited)


def _bars(db, symbol, frame, start, cursor, until, keep):
    if cursor >= until:
        return [], None, False
    has_anchor = cursor > 0 and cursor >= start and db.execute(
        'SELECT 1 FROM candles WHERE symbol=? AND frame=? AND opened=?', (symbol, frame, cursor)).fetchone()
    selected = db.execute('''SELECT opened,payload FROM candles
        WHERE symbol=? AND frame=? AND opened>=? AND opened<? ORDER BY opened LIMIT ?''',
        (symbol, frame, max(start, cursor+1), until, BAR_LIMIT+1)).fetchall()
    if not keep:
        _release(db)
    rows = []
    for opened, payload in selected[:BAR_LIMIT]:
        bar = json.loads(payload)
        if len(bar) < len(BAR_FIELDS) or bar[0] != opened:
            raise ValueError('历史 K 线字段不完整。')
        rows.append({key: int(value) if key in INTEGER_FIELDS else str(value)
                     for key, value in zip(BAR_FIELDS, bar)})
    return rows, selected[BAR_LIMIT-1][0] if len(selected) > BAR_LIMIT else None, bool(has_anchor)


def _arrow():
    try:
        return archive._arrow()
    except RuntimeError as error:
        raise ValueError('当前环境缺少 PyArrow，请使用官方 Docker 镜像读取或导出 Parquet。') from error


def _parts(db, group, cursor, until):
    # The primary key orders canonical paths by partition, then by first ID.
    # A compaction between pages may have merged the cursor into a larger part.
    # The first page inherits BEGIN from the HTTP handler. Subsequent pages
    # must pin the seek and the scan together again: otherwise a merge between
    # the two can move the next file below `lower` and look like end-of-data.
    if not db.in_transaction and db.execute('PRAGMA query_only').fetchone()[0]:
        db.execute('BEGIN')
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


def _bundle(db, data, params, now):
    """Preview first, then regenerate and verify all pages before sending a byte.

    Keep a single read snapshot for candles. Parquet readers instead use immutable
    IDs up to the original high watermark; compaction may change page boundaries,
    so the digest includes both page contents and exact continuation cursors.
    """
    args = params.copy()
    fmt = args.pop('format', 'json')
    expected = args.pop('digest', None)
    limit = _number(args.pop('batch'))
    if (not 1 <= limit <= BUNDLE_LIMIT or args.get('source') == 'options' or 'until' not in args
            or 'snapshot' not in args or fmt not in ('json', 'csv', 'parquet')
            or (fmt == 'json') != (expected is None)):
        raise ValueError('批量导出需先查询，再按快照预检 1 至 8 批。')
    # Never spill exports to the container's 32 MiB tmpfs. Only one page is
    # materialised at a time and no partial ZIP is sent on failure.
    out = io.BytesIO()
    parts = []
    manifest = dict(pages=parts, rows=0)
    with zipfile.ZipFile(out, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=1) as bundle:
        for index in range(limit):
            page = _page(db, data, args, now, keep=True, summarize=index == 0)
            if index == 0:
                manifest.update({key: page[key] for key in ('symbol', 'market', 'source', 'frame', 'kind',
                                'start', 'end', 'cursor', 'until', 'coverage') if key in page})
                args.pop('snapshot')
                args['until'] = str(page['until'])
            part = dict(cursor=page['cursor'], next=page['next'], rows=len(page['rows']), snapshot=page['snapshot'])
            if 'gaps' in page:
                part.update(gaps=page['gaps'], boundaryGaps=page['boundaryGaps'])
            if part['rows']:
                part['volume'] = f'{index+1:02d}'
                if fmt != 'json':
                    _, _, body = _download(page, fmt)
                    if out.tell()+len(body) > BUNDLE_BUDGET:
                        raise ValueError('压缩包过大，请减少批数后重试。')
                    bundle.writestr(f"{part['volume']}.{fmt}", body)
                    del body
            parts.append(part)
            manifest['rows'] += part['rows']
            manifest['next'] = part['next']
            del page
            if part['next'] is None:
                break
            if part['next'] <= part['cursor']:
                raise ValueError('分页未推进，请重新查询。')
            args['cursor'] = str(part['next'])
        _release(db)
        if 'coverage' in manifest:
            manifest['includesAllRows'] = manifest['cursor'] == 0 and manifest['next'] is None
        encoded = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
        manifest['digest'] = hashlib.sha256(encoded).hexdigest()
        if fmt == 'json':
            return manifest
        if expected != manifest['digest']:
            raise ValueError('批量导出期间数据或分页已变动，请重新查询。')
        manifest['format'] = fmt
        bundle.writestr('manifest.json', json.dumps(manifest, ensure_ascii=False, indent=2).encode())
    if out.tell() > BUNDLE_BUDGET:
        raise ValueError('压缩包过大，请减少批数后重试。')
    category = (manifest.get('kind') or manifest['frame']).replace(':', '_')
    name = (f"{manifest['symbol']}-{manifest['market']}-{category}-{manifest['start']}-"
            f"{manifest['cursor']}-{fmt}.zip")
    return name, 'application/zip', out.getvalue()


def query(db, data, params, now):
    """Return a page, a download or a bounded ZIP preview/export. Dates use UTC."""
    valid = {'symbol', 'market', 'source', 'frame', 'kind', 'start', 'end', 'cursor', 'until',
             'format', 'snapshot', 'batch', 'digest'}
    if set(params)-valid or not all(isinstance(v, str) and 0 < len(v) <= 64 for v in params.values()):
        raise ValueError('历史查询参数无效。')
    if 'batch' in params:
        return _bundle(db, data, params, now)
    if 'digest' in params:
        raise ValueError('历史查询参数无效。')
    return _page(db, data, params, now)


def _page(db, data, params, now, *, keep=False, summarize=True):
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
        if summarize and fmt == 'json':
            page['coverage'] = _coverage(db, symbol, market, frame, key, start, end, until)
        rows, more, anchor = _bars(db, symbol, key, start, cursor, until, keep)
        gaps = sum(max(0, (b['openMs']-a['openMs'])//WIDTH[frame]-1) for a, b in zip(rows, rows[1:]))
        boundary = max(0, (rows[0]['openMs']-cursor)//WIDTH[frame]-1) if rows and anchor else 0
        page.update(frame=frame, limit=BAR_LIMIT, gaps=gaps, boundaryGaps=boundary)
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
