# 本地看盘：数据口径

研究客户端只能查询当前关注池。输入的 `symbol` 是完整合约名（如 `BTCUSDT`），时间戳为 UTC 毫秒。行情查询使用服务器已有的只读数据库，不触发临时订阅、补采、外部行情请求或旧预测台账写入。看盘不是下单，也不会自动发布报告。

## 在本地验证假设

进入 `marketdatahub-analyst/scripts` 目录。以下第一条命令使用已配置的研究凭据，只请求一次 `candles`，在本机计算；第二条只读取保存的文件，可断网复算。`--save` 只创建新文件，不覆盖已有文件。文件包含版本、参数、K 线、接收凭据与输入指纹，不含连接配置。离线复算不能改变币种、规则或参数。

```sh
python3 mdh.py study BTC --rule breakout --frame 15m --bars 1000 --hold 4 --oos 30 --fee 4 --slippage 2 --save btc-breakout.json
python3 mdh.py study BTC --replay btc-breakout.json
python3 mdh.py study ETH --rule flow --frame 5m --hold 3
```

已经按[日归档同步说明](ai-archive.md)安装本地依赖并下载对应日期的镜像时，可用 `--mirror ROOT --at UTC毫秒` 完全离线研究。把示例截止时间换成已同步窗口的时刻。`ROOT` 是同步时的镜像根目录，不是某一天的目录。该模式不会向服务器补取缺口；可加 `--save` 保存输入，后续 `--replay` 复算时无需镜像或连接配置。`--mirror` 与 `--replay` 不可同时使用。

```sh
python3 mdh.py study BTC --mirror ~/.local/share/marketdatahub/archives --at 1797724800000 --rule flow --frame 5m --bars 200 --save btc-mirror.json
python3 mdh.py study BTC --replay btc-mirror.json
```

- `breakout`（默认）：收盘超过前 20 根最高价或低于最低价，且成交额至少是前 20 根中位数的 1.5 倍，按突破方向模拟。
- `flow`：连续 3 根主动净买占比均不低于 10% 且该区间上涨时模拟做多；均不高于 −10% 且区间下跌时模拟做空。
- 在线时可指定 `--at` UTC 毫秒；否则以服务端该次响应的 `asOf` 为统一截止。`--bars` 为 200–1,000 格，`--hold` 为 1–24 根。按时间格切分样本内外，各段重新预热，信号收盘后隔一根再入场，每隔 `hold` 根评估，持仓互不重叠。研究只拿到截止时刻的一个版本，**每根信号输入的接收时间必须早于入场**；后来修订而无法证明当时版本的窗口被保守排除。事后标签使用统一截止时已知的价格。
- 先看 `coverage`、`train/test.slots` 和 `skipped`。`missingInput` 为输入或等待格缺失，`lateRevision` 为版本接收过晚，`missingFeature` 为成交额或主动流不可用，`noTrigger` 是规则未触发，`missingOutcome` 是持仓期缺口，`stopped` 为权益已归零。没有可完成交易时收益率、胜率和回撤均为空。`recent` 各段只列最近 10 笔，统计使用全段。
- `train`、`test` 的主结果是多空混合策略；**只看做多请读 `test.bySide.long`，只看做空请读 `test.bySide.short`**，样本内用 `train.bySide` 对照。两个方向分别从净值 1 开始，以各自全段交易独立计算 `count`、期末 `equity`、`netPct`、`drawdownPct` 和 `winPct`。一个账户归零只停止该账户，另一个仍在原时间格继续模拟。因此不能将两个方向的收益率相加，也不要用混合账户的 `recent` 或 `skipped` 推算单方向表现。
- 每次按当前权益 1 倍名义本金，入场、出场分别扣手续费与滑点。`netPct` 是扣这两项后的模拟复利收益，`drawdownPct` 是平仓后权益的最大回撤。**未计资金费、冲击、清算和持仓内浮亏**；本地假设研究与可附在报告上的服务端 `backtest` 口径不同，不能代替报告的到期核验。

## 选择视图

| 视图 | 参数 | 主要内容 |
| --- | --- | --- |
| `market` | 无 | 关注池实时报价、24h 涨跌、1h 净主动买额与持仓变化、短周期趋势；过期报价为空 |
| `snapshot` | `symbol` | 单币完整分析、五周期证据、关键价位、实时规则预测、最近一小时质量摘要 |
| `quality` | `symbol`、可选 `hours` | 研究仓成交 ID、分钟末盘口、补采、断流、独立的采集诊断 |
| `orderflow` | `symbol`、可选 `hours` | 5m 主动流、CVD、同期现货与基差、近期成交抽样、研究仓大单与强平 |
| `depth` | `symbol`、可选 `hours` | 实时前 20 档、前十档压力、盘口摘要及最近 30 分钟热力快照 |
| `derivatives` | `symbol`、可选 `hours` | 当前 OI、标记价、指数价、预估费率、已结算费率、多空比及主动买卖比 |
| `candles` | `symbol`、可选 `frame`、`limit`、`at` | 具备接收凭据的已收盘 K 线；默认 `5m`、120 个时间格，最大 1,000 格 |
| `history` | `symbol`、可选 `at` | 截止时刻前 30 天同形态样本、前后分段统计、最近 10 个样本时间 |
| `features` | `symbol` 或逗号分隔的 `symbols`；可选 `factor`、`horizon`、`frame`、`days`、`oos`、`at` | 因子目录、样本外统计、衰减与横向矩阵；首币为主，最多 8 币、24,000 个时间格 |
| `backtest` | `symbol`；可选 `strategy`、`frame`、`days` 或 `start` + `end`、`fee`、`slippage`、`hold`、`oos` | 固定规则回测、样本内外、滚动验证、成本、风险、缺口和输入指纹 |

`hours` 可取 1、4、12、24；质量默认 24h，其余默认 1h。`candles` 允许项目已采集的分钟至日级合约周期以及 `spot_1m`、`spot_5m`，不支持周线。`rows[].t` 为开盘时间，`received` 为版本接收时间，`quote` 为 USDT 成交额，`flow` 为净主动买额占比（非百分数）。`orderflow` 中 `flow`、`basis` 按收盘时刻标记，`warehouse` 按开盘标记；CVD 遇缺口重算。大单门槛为 10 万 USDT，强平是交易所已推送的快照，不是全市场总额。

## 时间、质量和预测边界

- 分析其他合约时请同时关注 `BTCUSDT` 作为基准。完整预测依赖连续多周期数据，包括目标合约至少 35 根日线与 289 根 5m 收盘；刚上市或刚开始采集时可能只有观察数据。`analysis.ratios.takerlongshortRatio.timestamp` 是交易所原始的 5m 桶起点（北京时间文本）；`derivatives.taker[].t` 已换成该桶结束时间（UTC 毫秒），比较 OI 时要对齐同一时点。
- 实时查询优先用交易所校时。缺失、超时或偏差超过 3 秒会提示，并禁止生成可发布预测。`snapshot` 不接受历史时刻；报价、行情、持仓等必需输入校验失败时 `forecast` 为空。`analysis` 可能仍有部分证据，先读 `evidence.warnings`。方向分值未经校准，不是历史胜率或盈利概率。
- 历史接收记录使用采集主机当时的时钟。若主机时钟偏慢导致记录的接收时间早于交易所收盘时间，研究会排除无法确认时序的版本，不会用当前偏移量重写旧记录。请保持主机时钟同步。
- `quality` 以最近整分钟为右开边界，独立比对合约和现货在仓库内相邻的聚合成交 ID，不依赖补采队列。每市场最多检查 32,768 个 ID 段，截断会标明；首尾之外的漏采无法推断。盘口只认可每分钟最后 5 秒（核心币）或 15 秒内的观测。无成交、无同名现货、归档尚未完成均可能造成空格，不等于已丢失数据。`diagnostics` 使用近 24 个自然小时的遥测及独立审计窗口，不是捕获率。
- `candles` 只返回在截止点 **之前** 已收到的版本，不拿后来补齐或修订的价格替代。`history` 用最近 21 根连续 15m 收盘定义形态；历史信号必须在模拟入场前可知，信号收盘后再等待一根入场。收益窗口各为 1 小时，互不重叠、不跨 70% 分割点、不侵入当前形态。样本不足 5 个的分段不显示分布。这里是历史价格变化，未扣交易成本。
- `features` 与 `backtest` 固定使用 `asof` 信号（入场前的接收凭据），事后收益标签按查询时可用的最新修订计算，不是历史数据库副本。周期为 `5m`、`15m`、`1h` 或 `4h`，1–90 天，样本外比例 `oos` 为 20、30、40 或 50。因子 `horizon` 为 1、3、6、12 或 24 根。回测策略为 `trend` 或 `reversal`，`hold` 为 1–48 根，日期按 UTC 自然日（含结束日）；`fee` 与 `slippage` 为单边基点，默认 4、2。只计入有观测凭据的资金费，未知不代表费用为零。固定规则回测不代表 AI 解读的实盘收益。
