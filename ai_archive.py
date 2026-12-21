"""Read-only transfer of catalogued, immutable Parquet. No filesystem paths on the wire."""

import hashlib
import re
from pathlib import Path

import archive
import backup
import compaction
import history
from storage import event_day


MAX_PARTS = 20_000  # One SQLite statement, no pagination across moving catalogs.
MAX_BYTES = 24 * 1024**2
KIND = re.compile(r'[a-zA-Z0-9:_-]{1,64}')
SHA = re.compile(r'[0-9a-f]{64}')


def _describe(part):
    if (part.market not in ('spot', 'futures') or not KIND.fullmatch(part.kind)
            or not SHA.fullmatch(part.checksum) or not 0 < part.size <= MAX_BYTES
            or not 0 < part.rows <= part.last-part.first+1
            or part.path != archive.part_path(part.group, part.first, part.last)):
        raise ValueError('分片元数据异常，无法同步。')
    return dict(market=part.market, kind=part.kind, first=part.first, last=part.last,
                rows=part.rows, bytes=part.size, sha256=part.checksum)


def query(db, root, view, args, now):
    if db is None:
        raise OSError('行情数据库未就绪。')
    if not isinstance(args, dict) or not all(isinstance(x, str) for x in args.values()):
        raise ValueError('归档查询参数无效。')
    day = args.get('day', '')
    history._midnight(day)
    if not '1970-01-01' <= day <= event_day(now):
        raise ValueError('请指定已开始的 UTC 日期。')
    if view == 'manifest' and set(args) == {'day'}:
        # Limit before sorting: an unmerged day could have hundreds of thousands of rows.
        rows = db.execute(f'SELECT {compaction.COLUMNS} FROM archive_parts WHERE day=? LIMIT ?',
                          (day, MAX_PARTS+1)).fetchall()
        history._release(db)
        if len(rows) > MAX_PARTS:
            raise ValueError('该日分片过多，请等待后台合并后重试。')
        parts = []
        previous = None
        for row in sorted(rows):
            part = compaction.Part(*row)
            if previous and previous.group == part.group and previous.last >= part.first:
                raise ValueError('归档索引重叠，无法同步。')
            parts.append(_describe(part))
            previous = part
        return dict(version=1, day=day, asOf=now, parts=parts)

    if (view != 'part' or set(args) != {'day', 'market', 'kind', 'first', 'last', 'sha256'}
            or args['market'] not in ('futures', 'spot') or not KIND.fullmatch(args['kind'])
            or not SHA.fullmatch(args['sha256'])):
        raise ValueError('分片查询参数无效。')
    first, last = history._number(args['first']), history._number(args['last'])
    path = archive.part_path((day, args['market'], args['kind']), first, last)
    part = compaction.indexed(db, path)
    history._release(db)
    if not part or _describe(part)['sha256'] != args['sha256']:
        raise ValueError('分片已变化，请重新同步该日清单。')
    # A merge after lookup either leaves an immutable open descriptor, or the
    # request fails before publication. Never hold a merge lock for an HTTP client.
    with backup._read(part.file(Path(root))) as source:
        data = source.read(part.size+1)
    if len(data) != part.size or hashlib.sha256(data).hexdigest() != part.checksum:
        raise ValueError('分片校验失败，请核对归档。')
    return data
