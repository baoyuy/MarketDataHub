# 命令速查

以下为 `scripts/mdh.py` 子命令。输入 `BTC` 或 `BTCUSDT`，默认币安 USDT 永续。普通在线调用使用 Python 3.9+ 标准库，命令成功输出一个 JSON 对象，错误时以非零状态退出。数值时间均为 UTC 毫秒；向用户报告时转北京时间。空值是缺测，不是零。多次实时请求不保证同一个快照。

| 目的 | 例子 | 解释 |
| --- | --- | --- |
| 市场扫描 | `scan --sort net1h` | 当前关注池按 `changePct`（默认，24h）、`net1h`（USDT）或 `oiChange1h`（%）降序；过期项不参与排名 |
| 流向 | `orderflow ETH --hours 4` | `flow` 为 5m 主动净买和 CVD，`basis` 为期现对照；`warehouse` 按开盘标时。`tape` 是抽样，不外推全市场 |
| 盘口、衍生品 | `depth SOL`、`derivatives SOL --hours 12` | 前 20 档、前十档压力、最近热力快照；OI、标记/指数价、主动买卖与大小户多空比、已结算与预估费率分列 |
| 完整性 | `quality BTC --hours 24` | 合约与现货成交内部 ID 跳号、冲突、盘口分钟末缺格、补采和中断。内部连续不保证两端无遗漏；归档滞后也可能造成缺测。上述四命令的小时选项为 1、4、12、24 |
| 历史相似 | `history BTC` | 前 30 天内 21 根 15m 形态，信号后多等一根入场；1h 非重叠，前后 70/30，分段不足 5 个不报分布。未扣成本 |
| 截止点数据 | `candles BTC --frame 15m --limit 120` | 与 `history`、`features` 一样可指定 `--at UTC毫秒`。只取截止前已收到的已收盘版本，不填缺口。单次不超过 1,000 格 |
| 多币多因子 | `features BTC ETH SOL --factor flow --horizon 3 --frame 15m --days 14` | 至多 8 币，共 24,000 格；首币报告因子统计，矩阵横向比较。可用 `momentum`、`flow`、`oi`、`book`、`basis`、`large`、`cvd` 等。前瞻为 1/3/6/12/24 根 |
| 固定策略 | `backtest BTC --strategy trend --frame 15m --days 30 --hold 4 --oos 30 --fee 4 --slippage 2` | 服务端 `trend` 或 `reversal`，1–90 天或 `--start YYYY-MM-DD --end YYYY-MM-DD`（UTC 含结束日）。入场前已收到的信号，双边成本，计已观测资金费，查 `warnings`、`test`、`walkForward`、指纹。不是 AI 报告实盘收益 |
| 本地假设 | `study BTC --rule flow --frame 15m --bars 1000 --hold 4 --save /指定目录/新文件.json` | `flow` 为连续三根净占比同向至少 10% 且区间价格同向；`breakout` 为突破前 20 根高低且量比至少 1.5；固定网格，延迟一根，不跨缺口，缺少原始版本则跳过。仅计手续费和滑点，不计资金费。保存路径仅在需要时指定且不得已存在 |
| 离线复算 | `study BTC --replay /指定目录/文件.json` | 只使用提供的原始输入和固定参数，不加别的选项，不需连接 |
| 旧报告 | `reports BTC --limit 10`、`review --errors --limit 5` | `next` 非空可用 `--before 数字`。指定报告用 `review --id 数字`，不再附币种或过滤项。查看原始数据质量、假设、当时解读与到期核验 |

策略研究周期为 5m/15m/1h/4h，样本外比例 `--oos` 为 20/30/40/50%，`--fee` 与 `--slippage` 是单边基点。先说明假设和方案，再看测试集。不要按测试集反复调参再把它称为样本外。`study` 默认联网取 K 线、在本机计算；做多和做空各看 `test.bySide.long` 与 `test.bySide.short`，不能用混合绩效或最后十笔代替。

仅用本地数据时，只运行 `offline`、`study BTC --replay 已保存的输入.json` 或 `study BTC --mirror 现有镜像根目录 --at 截止毫秒 --rule flow`。后者可加 `--bars 200 --frame 15m --hold 4 --oos 30` 等。缺少文件时询问本地路径，不主动联网或同步。样例绝不能代表真实行情。

## 每日镜像

`sync-day yesterday --dry-run` 估算上一 UTC 事件日的传输量。镜像是全日所有已登记品种和类型，可能数 GiB；仅在用户要求下载并确认范围后执行 `sync-day yesterday`，`--days 3` 向前覆盖三日。可指定 `--root 目录`；默认 `~/.local/share/marketdatahub/archives`。不用全目录通配符，保留原清单与分片，失败后重跑同一命令。

`offline yesterday --symbol BTC` 使用本机 DuckDB 核对合约聚合成交编号、重复、冲突和净额。可用 `--market spot --kind aggTrade` 或 `--kind depth20`、`--as-of UTC毫秒`。仅需本地镜像和本机安装的 `requirements.txt` 依赖，不要求绑定服务；对缺口或冲突不输出确定净额。不自动写定时任务或删除旧镜像。
