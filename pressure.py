"""Back off optional work on the live volume. Never prune or stop the raw writer."""

import shutil
import threading
from pathlib import Path


GIB = 1024**3
LABELS = ('正常', '减速', '暂停批处理', '紧急')
GUIDANCE = ('正常采集与回建', '历史修补、日包核对与仓库回建降速，请规划扩容',
            '暂停历史修补、日包和仓库回建；保留近期修补与实时采集，请尽快扩容',
            '立即扩容！暂停批处理和近期成交补写，优先接收与归档；磁盘写满仍会中断采集')
_lock = threading.Lock()
_last = None


def classify(total, free, previous=0):
    if not total or free is None:
        return 2  # Unknown capacity is not permission to start a large download.
    for rank, percent, floor in ((3, 5, GIB//2), (2, 10, GIB), (1, 20, 2*GIB)):
        # Require an extra percentage point (and 64 MiB on small volumes)
        # before resuming a paused worker after a scratch file disappears.
        margin = max((total+99)//100, GIB//16) if previous >= rank else 0
        if free < max((total*percent+99)//100, floor)+margin:
            return rank
    return 0


def level(root):
    global _last
    root = Path(root)
    try:
        disk = shutil.disk_usage(root)
    except OSError:
        return 2
    with _lock:
        previous = _last[2] if _last and _last[:2] == (root, disk.total) else 0
        value = classify(disk.total, disk.free, previous)
        _last = root, disk.total, value
        return value


def summary(total, free, heartbeat=None):
    previous = heartbeat if type(heartbeat) is int and 0 <= heartbeat <= 3 else 0
    value = classify(total, free, previous)
    return dict(level=value, label=LABELS[value], guidance=GUIDANCE[value])
