# 将日归档同步到 Mac，在本地研究

先配置 MarketDataHub 研究凭据。镜像只用受限的 `GET /api/ai/manifest` 和 `GET /api/ai/part`，不需 SSH、管理员会话、交易所密钥或服务器数据库权限。服务端不安装 DuckDB。离线查询不加载连接配置，也不需要联网。

## 先估算，再同步

以下命令在仓库根目录执行，使用本地 Python 3.12。`yesterday` 指上一个已结束的 **UTC 事件日**，可替换为 `YYYY-MM-DD`。接收和入档可能晚于该日。

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r skills/marketdatahub-analyst/requirements.txt
.venv/bin/python -B skills/marketdatahub-analyst/scripts/mdh.py sync-day yesterday --dry-run
.venv/bin/python -B skills/marketdatahub-analyst/scripts/mdh.py sync-day yesterday
.venv/bin/python -B skills/marketdatahub-analyst/scripts/mdh.py offline yesterday --symbol BTC
.venv/bin/python -B skills/marketdatahub-analyst/scripts/mdh.py offline yesterday --market spot --kind depth20 --symbol SOL
```

- `sync-day` 同步该日**全部市场、币种及数据类型**，不是只下载当前币种。初次下载可能达数 GiB。`--dry-run` 只拉清单、校验已存在内容并预估 `downloadBytes`，不创建镜像。`--root` 指定本机专用目录，默认 `~/.local/share/marketdatahub/archives/`，不建议放在代码库、共享目录或自动上传盘。同步和查询须指定同一个目录。
- `sync-day yesterday --days 3` 从昨日向前逐日重扫三天（范围 1–31 天），捕获合并及历史补写。**每一日独立提交**，某日为空、失效或传输中断即停止，之前完成的日期仍有效。首次上线不满三天可先用 `--days 1`。旧日期有补写时请重新同步对应日期，未自动扫描整个历史。
- 单次日清单来自同一 SQLite 快照，最多 20,000 片，每片最多 24 MiB。同步中遇到服务器合并使原文件退役，请重新执行同一命令，已验证的内容会复用。如分片超限，先确认服务端分片合并是否正常。单日镜像需额外保留 256 MiB 空间；大查询还可能需要额外本地临时空间。
- 每个对象名由内容的 SHA-256 决定。接收、写入回读、复用及离线查询时都核对大小和摘要。旧清单保留到该日所有对象就绪后再原子切换，不默默接受清单时间倒退或原区段消失。出现损坏时不要直接删除原文件；先换独立目录重新同步并核对。旧分片和中断下载留下的已验证对象不自动删除，可能占用额外磁盘。**不要对镜像目录使用 `*.parquet` 全量扫描**，合并前后的两个版本可能同时存在。
- `manifest.json` 的 `asOf` 是拉取清单时的服务端毫秒时间，不是该日最后行情时间，也不代表所有数据完整。镜像只含清单中的分片，不含未归档队列、管理员卷、AI 报告、SQLite 或 WAL，不替代[独立备份](backups.md)。

## 如何解释离线结果

`offline` 返回原始行数、最早和最晚事件时间、最晚接收时间。指定 `--as-of 毫秒` 时，仅看事件时间、服务器接收时间均不晚于截止时刻的记录；这不等同于模拟当时的入库或报告发布时间。历史 K 线的 `event_time` 可能是开盘时间，研究收盘信号还须另行检查收盘边界、接收及修订版本。

默认 `--market futures --kind aggTrade`。同市场同币种按聚合成交 ID 去重，按成交时间、价格、数量和方向识别冲突。返回 `uniqueIds`、重复行数 `duplicates`、冲突 ID 数 `conflicts`、非法行数 `invalid`、序号跳跃处数 `gapCount`、区间内缺号数 `missingIds` 和最多 32 段明细。发现缺号、冲突、无样本或非法行时 `flow` 为空；正常时按主动方统计近似成交额（USDT）。序号连续不能证明首尾之外、跨日或未订阅时段没遗漏；缺号也不等于交易所一定发布了相同数量的事件。该命令不触发修补。

扩展本地研究可在 Skill 的 `scripts/` 目录调用 `mirror.verified_files`。例如以下查询只读清单中的合约 20 档快照，找到实际事件时间间隔较长的相邻样本；间隔不是断网原因证明。

```python
import duckdb
import mirror

as_of, files = mirror.verified_files(mirror.DEFAULT, 'yesterday', 'futures', 'depth20')
with duckdb.connect(':memory:') as db:
    rows = db.execute('''
        SELECT event_time, event_time - lag(event_time) OVER (ORDER BY event_time) AS gap_ms
        FROM read_parquet(?, hive_partitioning=false)
        WHERE symbol=? AND market='futures' AND kind='depth20'
        QUALIFY gap_ms > 5000 ORDER BY gap_ms DESC LIMIT 20
    ''', [files, 'BTCUSDT']).fetchall()
print(as_of, rows)
```

## 用多日镜像离线验证策略假设

`study --mirror ROOT --at UTC毫秒` 从本机镜像取合约 K 线，不读取在线配置、不自动下载缺档，也不向服务端发布结果。以下示例的截止点为 2026-01-04 00:00:20 UTC，200 根 15m K 线覆盖 1 月 1 日 22:00 至 1 月 4 日 00:00（不含），因此需要 **1 月 1 日至 3 日**三个 UTC 事件日的镜像。请改成实际已采集的日期；如需下载，先单独使用 `sync-day 2026-01-03 --days 3 --dry-run` 估算流量。

```bash
.venv/bin/python -B skills/marketdatahub-analyst/scripts/mdh.py study BTC \
  --mirror ~/.local/share/marketdatahub/archives --at 1767484820000 \
  --frame 15m --bars 200 --rule flow --save /private/tmp/mdh-btc-20260104.json
.venv/bin/python -B skills/marketdatahub-analyst/scripts/mdh.py study BTC \
  --replay /private/tmp/mdh-btc-20260104.json
```

- `--at` 必填且不能在未来。可选 `5m`、`15m`、`1h`、`4h`，窗口为 200–1,000 格，按 UTC 对齐至最后一个已收盘边界。只接纳清单中对应合约、周期、市场的 `source=candle`，接收时间必须严格早于统一截止点。例中的 20 秒余量并不确保最后一根已入档。
- 镜像没有完整的 SQLite 修订链，因此规则比[在线取数](ai-market.md)保守。只采用带原始摘要及 `r0:websocket` 或 `r0:rest` 凭据的单一版本。收盘前收到、到下一根收盘时才收到、明确标为补写、缺凭据、截止前出现多版本或冲突的格子均排除；截止时及以后收到的修订不参与选择。`flow` 是主动买卖成交额差除以总成交额，成交额为零时无此特征。
- 较早日的清单可早于 `--at`，只代表当时已归档的内容，**不含其后补写的记录**。若清单或该周期分片缺日，会告警并原样保留缺口；整个区间无对应镜像、已登记文件丢失、摘要异常或读取超限时停止。一次最多验证 4,096 个所选分片、合计 256 MiB，单个研究窗口最多检查 `3 × bars + 128` 条候选记录。
- 用 `--save` 保存当次筛选后的输入及指纹，可在镜像变化后用 `--replay` 复算。保存路径必须是新文件，不能覆盖旧研究。规则、费用及统计口径见[研究说明](ai-market.md)。

## 可选：Mac 定时增量同步

没有自动安装常驻任务。先手动完成一次同步并确认空间、流量和所用 Python 环境，再按需使用 macOS `launchd`。将下面示例保存到 `~/Library/LaunchAgents/local.marketdatahub.archives.plist`，将两处 `/ABSOLUTE/MarketDataHub` 换成自己的仓库绝对路径；如项目位于受 macOS 限制的桌面目录，先确认用户任务能访问该目录。不要把凭据写进 plist 或命令行。该任务使用默认 `~/.config/marketdatahub/analyst.json`；如采用其他配置路径，请在 plist 的 `EnvironmentVariables` 中仅设置 `MDH_ANALYST_CONFIG` 路径。

```xml
<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
  <key>Label</key><string>local.marketdatahub.archives</string>
  <key>ProgramArguments</key><array>
    <string>/ABSOLUTE/MarketDataHub/.venv/bin/python</string>
    <string>-B</string>
    <string>/ABSOLUTE/MarketDataHub/skills/marketdatahub-analyst/scripts/mdh.py</string>
    <string>sync-day</string><string>yesterday</string><string>--days</string><string>3</string>
  </array>
  <key>StartCalendarInterval</key><dict>
    <key>Hour</key><integer>15</integer><key>Minute</key><integer>30</integer>
  </dict>
</dict></plist>
```

按 Mac 当地时间每天 15:30 运行，仅执行镜像同步，不调用 AI、发布研究报告或更改服务。登录会话退出或设备关机期间请检查是否漏跑。执行下面前两条命令验证并加载，第三条用于查询状态；最后一条仅在需要停用时执行。

```bash
plutil -lint ~/Library/LaunchAgents/local.marketdatahub.archives.plist
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/local.marketdatahub.archives.plist
launchctl print "gui/$(id -u)/local.marketdatahub.archives"
launchctl bootout "gui/$(id -u)/local.marketdatahub.archives"
```
