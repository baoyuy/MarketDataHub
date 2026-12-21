# MarketDataHub

币安 USDT 永续[行情终端](docs/terminal.md)。选中一个合约，就能在同一页查看 K 线、盘口、成交、资金流和多周期趋势，也能锁定历史收盘时刻复盘。服务器通过 Docker 持续采集合约和现货公开行情，按日归档 Parquet，支持因子研究、组合模拟和预测核验。Mac 上的 Codex Skill 可按需分析。项目不需要交易所密钥，不接入交易或模拟账户。

## 快速启动

在仓库根目录执行以下命令。需要 Docker Engine 24+ 及 Docker Compose v2.20+；仅使用行情看板无需配置 SSH、Python 或 Node.js。

```sh
docker compose build collector
docker compose up -d --no-build --pull never
docker compose exec web python3 -B admin.py set-password  # 仅首次设密或主动重置时执行
docker compose ps
```

打开 [http://127.0.0.1:8080](http://127.0.0.1:8080)，用唯一管理员账号（默认 `admin`）和刚设置的密码登录。没有默认密码。首次启动需要等待公开行情回补。采集器需要能访问币安的合约和现货 REST、WebSocket 服务。部署到远端时，可用 `ssh -N -L 8080:127.0.0.1:8080 deploy@your-server` 建立隧道，或配置 [HTTPS 反向代理](#单管理员登录)。

默认使用两个独立的 Docker 命名卷：`hub-data` 存放行情，`hub-admin` 只挂给 Web，存放管理员密码哈希。**从 v1.0.0/v1.0.1 或独立登录服务升级请先阅读[内置登录迁移步骤](#从旧版迁移到内置登录)，首次切换不能只更新镜像。** 已有 systemd 采集数据的服务器请先阅读[从旧服务迁移](#从旧服务迁移)。

## Web 仪表盘

**[v2.1.0](docs/releases/v2.1.0.md) 可直接升级到 [v2.2.0](docs/releases/v2.2.0.md)**，无需迁库、重建归档、增加服务或重设账号。升级前请给整个行情卷做一致性快照或停写备份（包括 SQLite、WAL、接收缓冲、台账、实验和归档），单独备份管理员卷、部署配置和更新器状态。保持 Compose 项目名、挂载与 UID/GID 不变。受管部署点击左上角「版本号 → 检查更新」，核对目标后点「立即更新」；未启用更新器时按 [Docker 手动更新](#从-github-container-registry-更新)操作。切换期间可能遗漏无法回补的实时事件，回退镜像不还原数据。Web 重建后用原账号登录，到「系统管理」检查服务心跳、关注列表和归档队列。见[在线更新](#在线更新)和[备份指南](docs/backups.md)。

从 v1.3.0、v1.5.0、v1.7.0 或 v1.9.0 跨版本升级的用户请同时参考 [v2.0.0 说明](docs/releases/v2.0.0.md)。无需逐个安装中间版本。初次启动会补建索引及新表，请留足磁盘和启动时间，在「数据中心 → 研究仓库」查看进度。旧版菜单可能只显示 `sha-xxxxxxx`，请先核对发布提交。**在线巡检和官方 1m 日包核对默认开启；自动备份、冷副本和外部通知默认关闭**。受管更新不要自行更改挂载。

### 默认首页：行情终端

- **选币看盘**：从自选列表或顶部搜索切换合约。中间是实时 K 线和成交量，右侧是订单簿、最近成交和大单样本。下方可在 1、4、12、24 小时之间切换，查看主动买卖、持仓、多空比、期现差、盘口和强平；资金费单独展示近 30 天实际结算。点击「多币对比」进入联动看盘。
- **锁定复盘**：悬停已收盘 K 线查看该时点；点击锁定，主图聚焦后按左右键逐根查看，按 `Esc` 或点「返回最新」恢复。也可从「数据中心 → 历史回放」对当前永久关注的合约选择「在终端查看」。回看按观测时间采用最新修订，自选列表仍是最近报价。详见[终端操作与数据口径](docs/terminal.md)。
- **管理数据**：自选旁的「管理」进入「系统管理」，可永久增删关注。历史回放、研究仓库和数据质量都在「数据中心」。

### 量化研究

- **[AI 研究中心](docs/ai-analyst.md)**：用本机 Codex 扫描关注池、分析资金与行情、做历史研究；确认后将解读和可选回测发布到看板。从报告回看主图支撑阻力、核对冻结证据，服务器到期验证 1 小时方向。默认不发布，不在服务器运行模型。
- **[因子研究与多币矩阵](docs/studio.md)**：同一时点比较最多 8 个合约。首币可看 38 个因子的样本内外 IC、Rank IC、五档前瞻衰减、五分组收益、相关热图及覆盖；矩阵按指定因子跨币比较，支持回看北京时间、排序、筛选与 CSV 导出。
- **[组合模拟](docs/portfolio.md)**：按币种权重与多因子票权模拟，支持风险仓位、止损止盈与移动止损、滑点和费用压力测试、滚动样本外、保存对照和逐笔导出。模拟不发订单，不改变预测核验台账；原单币回测仍在「预测核验 → 回测实验室」。
- **[研究日报](docs/daily.md)**：UTC 00:15 后生成昨日快照，用当时的关注列表，支持历史查询、补报与下载。后续官方核验单列，不覆盖晨报。外部推送默认关闭。

### 看盘、回放和管理

- **行情终端**：支持 1m、5m、15m、30m、1h、2h、4h、6h、12h、1D、1W。对照币安时请选择同一 **USDT 永续合约的成交价**，不是现货、标记价或指数价。横轴按北京时间显示开盘时间，日线从 08:00、周线从周一 08:00 开始。价格精度取自交易所 `PRICE_FILTER.tickSize`。
- **实时 K 线**：出现「实时 · 未收盘」和倒计时时，最右一根为进行中的蜡烛。最新价、价格线、影线、成交量和 MA7/25/99 同步更新；十字线仍可查看历史。收盘时等待交易所确认，不用最后一次预览冒充收盘价。推送过期（15 秒）时撤下实时柱，报价栏回到独立的最新行情。图表断线会自动重连，历史快照模式只显示已收盘数据。
- **技术指标**：主图可切换 MA、EMA、布林带、VWAP20 和支撑压力线；成交量与量均线常驻，可加看 MACD、RSI 或 ATR。指标随十字线联动，当前柱每次修订都会重新计算；遇 K 线断档重新预热。实时预览不参与正式判分。
- **联动看盘**：同一条 5m 收盘时间轴上联动价格、成交额、持仓、CVD、实际资金费结算、大户持仓比、强平、基差与盘口，近 30 分钟的 20 档热力取实际快照。移动指针或按左右键定位，可缩放、平移、选择副图；布局保存在当前浏览器。顶部报价单独刷新，不是历史十字线报价。
- **多币对比**：联动看盘中最多选 6 个币种，以同一窗口首根开盘为各自零点。比较涨跌、相对 BTC 收益差（百分点）、持仓首尾变化、全窗主动净额、近 24h 最新结算、末根 5m 成交额相对前 12 根均值的量比。与 BTC 的相关性只用两者同时存在的相邻 5m 收盘收益对；少于 6 对或零方差时不计算。
- **合约研究**：按 1、4、12、24 小时切换，分为合约数据、多空分析、资金流向、爆仓监控、盘口分析和现货对比。见下方统计口径。
- **市场全景**：每 5 分钟采样在交易的 USDT 永续，展示市场宽度、成交额、涨跌幅、5m/1h 异动、近一小时走势和公告。可搜索、排序和永久关注；缺少对应基准的合约不参加异动排行。交易所中含中文等暂不能订阅的名称也计入统计，标记为「仅行情」。
- **异动提醒**：10 类条件，单币或全部关注，独立设置阈值与冷却时间。规则和触发记录保存在行情卷。可查最近 100 条触发记录、后续 15m/1h/4h 价格变化和合约、现货聚合大单。外部推送默认关闭，站内使用无需改部署；详见[规则口径、Telegram / 企业微信 / 飞书](docs/notifications.md)。
- **历史回放**：可查询已移除的交易对。合约支持上述 11 个周期，现货支持 1m、5m，按 **UTC 开盘日** 选择 1–366 天（含首尾），每批最多 2,048 根已收盘 K 线，可拖动或以 1×、2×、5×、10× 播放。原始归档按一个 UTC 事件日、市场、事件类型和交易对查询，按入库序号展示原始 JSON，每批最多 512 条，最深扫描 96 片或 24 MiB。播放可连续跨批、跳过空批，提示跨批 K 线缺口；回退栈最多 512 批。
- **历史导出**：明细显示北京时间，下载时间为毫秒。可选 CSV / Parquet 当前整批，或从当前批起导出最多 1、2、4、8 批的 ZIP（上限 24 MiB）。附 `manifest.json` 标明快照、行数、缺口和续传位置，空批只记清单；若预检后回补或合并导致变化，拒绝发送旧包，请重新查询。
- **[研究仓库](docs/warehouse.md)**：自动回建既有 Parquet，按成交时间 T 所属 UTC 日查询标准化成交及分钟资金流、盘口与强平；可核对冲突来源、下载当批 CSV 或定位原始归档。建仓进度不等于行情完整度。原始文件不因建仓被删除。
- **磁盘保护**：行情卷剩余低于 20% 或 2 GiB 时，历史任务降速；低于 10% 或 1 GiB 时暂停历史修补、官方日包和仓库回建；低于 5% 或 512 MiB 时也暂停近期成交修补并升级告警。回升超过各阈值再多 1 个百分点且至少多 64 MiB 后自动恢复。实时接收、普通 REST 采集与队列归档优先，保护不会自动删档或扩容，写满仍会中断。系统状态可查看[备份恢复点](docs/backups.md)和未保护时长。
- **预测核验**：最近十条正式预测、三个周期的成绩和到期状态。可切换 15m、1h、4h 复盘，查看最近 300 个累计准确率点、按北京时间发布日归组的日报和周报（各最多 90 期）及最近 100 条错判。规则估计与历史准确率分开显示，未核验的预测不计入准确率。
- **预测表现**：按发布时间和规则估计筛选，查看最近 10/30/100 次、方向、市场阶段、各预测规则版本、置信度分组和 1h 计划表现。只计原台账已核验结果；去重叠时按发布时间保留第一条，再选不早于上次锁定到期的预测。95% Wilson 区间仅供参考。版本样本并非同一市场环境，不能据此认定升级带来改进。锁定因子的方向吻合率只看不重叠样本中非零加权信号与到期突破同向的比例，震荡另列。
- **错判回放**：点「历史错判」行首的「回放」，先看原始预测、因子、权重和当时可用的证据，随后逐个 5m 收盘点播放或直接揭晓。没有对应的原始快照时不拿修订后的 K 线补作当时证据。发布后路径取当前库，可能含修订；到期采用原记录的 `dueMs` 和核验价，不重算台账。
- **回测实验室**：从「预测核验」进入，按 5m/15m/1h/4h、1–90 天做[历史回测](docs/backtesting.md)。对比最新修订、延后入场对照和当时已知信号。支持历史资金费、[风险与行情分组](docs/lab-risk.md)、三段滚动前推和 [15 项因子研究](docs/factors.md)。仅点「保存实验」才单独保存参数、版本、指纹和结果快照，不写入预测台账，不连接交易账户。
- **系统管理**：查看采集与核验心跳、失败任务、归档量、磁盘余量和按币种拆分的数据源监测。最近记录距今时长不等于网络延迟；窗口覆盖用于识别收盘缺口，成交、强平等不定期事件不计算完整率。永久增删关注时动态调整订阅，订阅被拒时按新名单重连。
- **数据质量**：按币种、市场、数据源查看任意历史日期的覆盖日历及日周月报，合约 11 周期、现货 1m/5m 和合约统计独立计算。查看 K 线修订、回放原日、按字段追溯差异。官方 1m 日包每日自动核对并补缺，可关闭；不覆盖已有数据。支持聚合成交自动修补、失败任务筛选及批量重试。无依据时不显示百分比，跳号不等于实际丢失。见[质量中心与修补边界](docs/quality.md)。
- **诊断和补缺**：分开查看 WebSocket、REST 兜底与分片登记时间；按币种查看 24 小时或 7 天[链路分位数](docs/telemetry.md)及七项评分证据。根据已确认的缺口创建[历史修补任务](docs/gap-jobs.md)，支持暂停、继续和重试，补后重新核算。
- **数据完整性**：系统页保留前一日首末观测之间的巡检和入档日统计，合并重写不计入新增。归档积压、容量等异常在各页面提示。见[可选备份与恢复演练](docs/backups.md)。
- **存储趋势与预算**：按 UTC 写入日、币种和类型定位大头，区分跨日补写和磁盘实际净增长。积累至少 24 小时有效样本后，估算 30/90/180/365 天用量和所需扩容。见[容量口径与在线巡检](docs/storage.md)。
- **归档巡检与冷副本**：自动分批复核在线 Parquet，也可在前端点「立即巡检」。发现异常可复制路径和校验码，从已有快照或[独立磁盘 / S3 冷副本](docs/cold-storage.md)提取到新目录。冷副本不删除在线原件，不释放主盘空间。
- **运行与存储**：系统页显示服务心跳、主库/WAL/接收缓冲文件大小、三层归档占用和归档队列流速。约每 15 秒采样，只有净消化积压时才估算清空时间。运行日志是采集器记录的状态变化和任务摘要（保存最近 500 条，页面筛选最近 200 条），不是容器原始日志。自管编排若已配置独立备份盘，可在页面保存计划、创建全量/增量快照、做校验及独立恢复演练。受管更新部署请用宿主机定时任务。
- **版本与更新**：点击左上角品牌下方的版本号，检查新镜像、查看对应的 GitHub 构建。启用[在线更新](#在线更新)后，管理员可一键升级、确认回退或退出登录；未启用时显示手动 Docker 步骤。

页面支持深浅主题及手机布局，图表使用 [TradingView Lightweight Charts™](https://www.tradingview.com/) 和 Canvas，脚本随镜像提供，不依赖外部 CDN。Web 写入关注配置、提醒规则、实验快照、运维设置和任务请求，由采集器完成数据核对和维护；未挂载数据库时仍可浏览本地历史快照。**登录页和会话校验随 Web 一起打包，无需额外的登录服务。**

### 合约研究的统计口径

- 持仓量（OI）区分实时报价与 5 分钟历史变化，当前资金费率与近 30 天实际结算分开展示。全市场账户、大户账户、大户持仓多空比按时间对齐，不跨缺口取值。
- 资金流向用已收盘 5m K 线的主动买入及总成交量、额计算。CVD 累计的是主动买量减卖量，USDT 累计净额另列，从窗口起点或缺口后重新累计，不表示链上资金进出。基差为同名永续与现货同一时刻的 5m 收盘价之差，不拿相邻时间或其他币对代替。
- 盘口展示双侧最多各 20 档，压力按前十档挂单金额计算。热力图从升级后开始每 15 秒留一份快照，滚动展示近 30 分钟，独立于研究时间窗口；不会重复写入原始归档。
- 强平按成交时间、方向、成交均价和已成交数量去重，以成交均价乘已成交数量估算金额。每 5 分钟汇总，附最近 100 条明细。仅统计收到的交易所强平快照，**不是全市场逐笔爆仓总额**；超出读取上限或分片暂不可读时会提示。盘口和爆仓页可见时约每 3 秒刷新，常规概览约每 15 秒刷新。

只在本机浏览已有快照（不启动行情采集）：

```sh
npm ci --ignore-scripts
python3 -B admin.py set-password  # 仅首次设置，本机凭据保存在 .mdh-admin/，与 Docker 卷独立
python3 -B web.py
```

## 可选：本机分析与预测同步

### 推荐：本地 Codex + AI 研究中心

安装仓库内的 [marketdatahub-analyst](skills/marketdatahub-analyst/SKILL.md)，通过「AI 研究 → 本地接入」在 Mac 终端绑定一次研究凭据，不需要 SSH 或服务器上的模型密钥。在新 Codex 会话中说「`$marketdatahub-analyst` 分析 BTC 的资金流和反证，先不要发布」。只有明确要求发布的报告才会进入 AI 研究中心，成绩与旧台账分开计算。看[首次接入与报告复盘](docs/ai-analyst.md)、[研究与回测口径](docs/ai-market.md)和[按日增量同步与离线分析](docs/ai-archive.md)。

### 旧版 NOFX 预测台账（SSH）

以下命令只适用于原「预测核验」台账，不是 AI 研究中心的接入步骤。

本机可将 `~/.codex/skills/nofx-futures-analysis` 链接到仓库内的 `skills/nofx-futures-analysis`。下文的 Mac 项目目录仅为示例。服务器 SSH 登录用户的 `~/market-data-hub` 目录需包含 `compose.yaml` 和部署所用的 `.env`（如有），并有运行 Docker Compose 的权限。客户端通过 `docker compose exec -T collector` 调用镜像内的 `bridge.py`，无需开放 RPC 端口。没有 `compose.yaml` 时兼容原 Python 进程部署。直接 REST 回退使用服务器的 `python3`。

在本机仓库根目录新建不提交的 `server-ssh.config`，替换真实地址、用户名及密钥路径。先通过可信渠道确认主机公钥，并在本机 SSH 中完成首次连接。

```sshconfig
Host herdr-kr
    HostName your-server
    User deploy
    IdentityFile ~/.ssh/id_ed25519
    IdentitiesOnly yes
```

在 Codex 中说「分析一下比特币」「继续分析」或「查看 BTC 最近十次准确率」。正式分析沿用固定八段结构，先给出唯一的 1 小时主方向、规则估计和执行条件。

在 Mac 终端进入项目，用只读预查确认服务可用。

```sh
cd ~/Desktop/MarketDataHub
python3 -B skills/nofx-futures-analysis/scripts/analyze.py BTC --draft
```

`via=MarketDataHub` 表示从服务器缓存读取。`status=complete` 表示核心数据通过校验。`missing` 列出缺项，现货和公告有独立的 `available` 标志。`seconds` 为脚本用时，不含生成中文回复的时间。

| 目的 | 在项目根目录运行 |
|---|---|
| 正式分析，完整新快照会锁定预测 | `python3 -B skills/nofx-futures-analysis/scripts/analyze.py BTC --refresh` |
| 同步已有预测和验证报告 | `python3 -B sync.py BTC` |
| 同步本机有正式预测的全部币种 | `python3 -B sync.py ALL` |
| 离线查看主周期成绩 | `python3 -B skills/nofx-futures-analysis/scripts/analyze.py BTC --stats` |
| 查看辅助周期成绩 | `python3 -B skills/nofx-futures-analysis/scripts/analyze.py BTC --stats --horizon 15m` |
| 查看最近十次错判 | `python3 -B skills/nofx-futures-analysis/scripts/analyze.py BTC --stats --errors-only --limit 10` |
| 只补验到期记录 | `python3 -B skills/nofx-futures-analysis/scripts/analyze.py BTC --verify` |

`--stats` 只读本机，使用前先同步。`--draft` 不写预测、快照或计划，也不会订阅新合约。未指定参数时最多复用 20 秒内的有效本机快照。正式分析后查看 `serverSync.state`，若为 `pending`，原预测已保存在本机，运行 `sync.py` 补传即可。同名预测或逐条判分文件的内容冲突时保留原件，停止同步。日报和周报随判分更新。

## 行情、永久关注与研究归档

- 自 v1.3.1，Go 管道输出的非空批次先写行情卷中的独立 `stream-spool.sqlite3`，主库与批次确认标记同时提交，再释放缓冲。异常退出重放已落盘批次；主库忙时继续暂存，积压约 64 MiB 后反压。系统状态显示本次进程接收、处理（含重放和控制消息）、待处理、重试和最近心跳。读取管道连续 20 秒无心跳时重启子进程。未到达缓冲的数据、硬盘故障、长时间反压导致的断连不在恢复保证内。
- K 线修订版本和接收来源随入档事件键保存，旧数据不伪造接收时刻。待归档数量与归档索引在同一事务变化，时间边界由索引提供；升级初次建索引可能需要额外磁盘空间和时间。官方镜像将 SQLite 排序临时文件放在行情卷，避免 32 MiB 临时盘不足；若待写队列异常庞大，请先排查归档并等待积压下降后再更新。
- `cmd/stream` 用 Go 维持合约和现货 WebSocket，以 250ms 批次透传所有已收到的事件，不再按秒覆盖同类事件。`collector.py` 监督进程，定时请求 REST、补齐缺口、计算技术指标，并将原始事件写入耐久队列。`storage.py` 管理 SQLite WAL、永久关注和归档索引，`archive.py` 写 Parquet。
- 首次初始化默认永久关注 BTC、ETH、SOL、XRP、DOGE、BNB。此后以「系统管理」中的配置为准，最多 32 个；容器重建或更新不会恢复已移除的默认项。其他币种第一次正式读取时仍可申请 24 小时临时关注，临时关注最多 12 个且受总数 32 个限制。
- 合约订阅上述 11 个原生 K 线周期，现货仍保存 1m 和 5m。初次回补最多 400 根，现货 5m 为 60 根。原数据卷可直接沿用，新增周期自动回补。合约在收盘后约 4 秒调度 REST 复核，长周期也会每 15 分钟检查一次；复核最近 3 根和上次成功确认以来的收盘记录，发现缺口会分页补齐。相同记录不重复归档，修订保留新版本。
- `latest` 保存供看盘使用的当前柱；只有推送明确标记收盘（`k.x=true`）或 REST 确认下一根已开始的记录才能进入 `candles`。研究快照仍使用原有周期和已收盘数据，存在缺口、收盘冲突或交易所时钟偏差超过 3 秒时拒用异常快照。
- 合约原始归档包括聚合成交、20 档盘口、最优买卖价、24h ticker、标记价、各周期 K 线和强平快照；现货原始归档包括聚合成交、20 档盘口、最优买卖价、24h ticker 和 1m K 线。原始推送包含盘中变化，1m 保留在 `kline_1m`，其余合约周期共用 `kline_multi` 分区，按原始 JSON 的 `k.i` 区分周期。增加订阅会增加归档量，请留意系统状态页的每日增量和可用空间。REST 回补的已收盘 K 线、OI、多空比、主动买卖比、资金费结算和其他序列也进入日归档。原始交易所 JSON 完整保留，并附加接收时间、市场、事件类型和内部序号。
- 实时持仓量约每 7 至 8 秒请求一次，以交易所更新时间为准。历史持仓和多空比按 5 分钟窗口增量更新。主动买卖比使用窗口开始时间。资金费率随标记价格更新，实际结算记录另行获取。公告仅覆盖币安近期发布的标题。
- 新增的 5 分钟统计缺口台账检查已知观测之间的缺口，自动回补限当前关注、近 28 天、每轮最多 300 点；未发布、超期和重试无结果不会标为补齐。重复轮询相同观测不重复入档，修订保留前后版本。迟到超过 30 秒的合法推送仍归档，但不更新当前行情。每个盘口采样窗只保留第一份派生摘要，原始推送另行保存；现货过期摘要须核对对应分片与原文后才淘汰。
- 盘口前十档摘要按 5 秒或 15 秒采样并保留 7 天，实时持仓量采样保留 90 天，全市场摘要保留 30 天。已收盘 K 线、5 分钟衍生品统计、资金费结算、正式预测和核验报告持续积累。建议定期检查磁盘和备份。
- 高频原始事件先写入 `raw_events` 队列，归档成功后才删除。归档目录为 `data/archive/date=YYYY-MM-DD/market=<futures|spot>/kind=<事件>/part-*.parquet`，按 UTC 日期分区，使用 ZSTD 压缩；`archive_parts` 保存有效分片行数、大小和 SHA-256。重启会先恢复原批次，逐行核对后才能复用同名文件。
- v1.5.0 [归档分层](docs/archive-compaction.md)：按 UTC 事件日将最近 7 天、7–89 天前、90 天前及更早的分片归入热/温/冷层。仍共用同一行情卷和索引，后续多片合并分别使用 ZSTD 6/9/12，不按层删数据、不改已有单片。磁盘占用随采集累积，分层不代替独立备份和扩容。
- 这里的“研究级全量”表示完整保存本程序实际收到的公开推送，并不等于交易所撮合引擎逐笔账本。币安聚合成交会合并同一撮合价格和方向的成交；强平流由交易所按约 1 秒提供最新快照；20 档盘口是周期快照，不是带连续 update ID 校验的全深度增量账本，因此不能用于交易所级订单簿重放。
- `bridge.py` 通过校验主机身份的 SSH 传输 gzip JSON，无额外监听端口。缓存过期或缺项时通过同一台服务器直取币安公开数据，返回 `via=herdr-kr` 和 `fallback` 原因。SSH 不可用会影响两条路径，主机身份异常时停止。不会用过期行情代替实时报价。

### v1.0.1：旧分片自动合并

**升级前先给整个数据卷做一致性快照或停写备份**，包含 SQLite、WAL、归档和其他数据。沿用原挂载与 Compose 配置，按[在线更新](#在线更新)或[手动更新](#从-github-container-registry-更新)更换镜像即可。不需要导出、重建索引或执行迁移脚本。首次启动会从旧索引初始化汇总；后台按 UTC 事件日、市场、事件类型分批合并**全部日期**的已登记小分片，包括今天和以后补到旧日期的数据。采集与写队列独立运行。

合并保持每个事件的十列原值和顺序，不抽样、不按重复键删行。仅在核对源文件、回读逐行比对、提交索引与清理清单、再次验证新文件后，才清理对应的原分片。正常会留下多个大分片、尚未满批的小分片和只有一份文件的分区。研究查询请以快照中的 `archive_parts` 为准，**不要直接扫描全部 Parquet 累加**，切换期间可能同时存在新旧文件。回退 v1.0.0 可继续读取和写入，不会还原原来的文件数量。

「系统管理」显示合并状态、累计减少分片数、校验行次、节省空间、按日期/币种/类型的用量、磁盘预警和剩余天数。币种占用是按分片内行数分摊的估算；重复率仅限已分析分片内部带键的记录。升级期间统计覆盖会逐步增加。详见[合并、校验与故障处理](docs/archive-compaction.md)。

## 预测和统计

1. 正式分析在本机锁定价格、区间、方向、规则估计、到期时间、版本及计划。按内容摘要比对，只上传缺少的正式预测。原始快照和日常观察计划留在 Mac。
2. `verifier.py` 每 10 秒检查新预测和新收盘。按锁定的 5 分钟收盘分别验证 15m、1h、4h。历史缺失时尝试补查，无法核实时暂缓判分。服务器不自行发布预测。
3. 主成绩只使用已验证的 1 小时样本，辅助周期单独统计。没有已验证样本时准确率为 `null`。同时保留最近 10、30、100 次和非重叠统计。规则估计未经校准。
4. 只有满足主方向、触发条件和风控要求的计划进入独立统计。同一触发只计一次。胜率只比较明确先触达目标或止损的样本，净期望含可定价的超时结果，扣除估算成本。详见 [判分及计划规则](skills/nofx-futures-analysis/references/forecast.md)。
5. 日报和周报按北京时间的预测发布日归组，周一为一周起点。仅生成有预测的周期，跨日到期后更新原发布日的报告。下次正式分析或运行 `sync.py` 时同步到 Mac。无外部消息推送。

每个币种的文件放在 `data/klines/<SYMBOL>/`。

| 路径 | 内容 |
|---|---|
| `predictions/*.json` | 每个正式快照一份原始预测 |
| `reports/*.json` | 各周期判分、计划测算及阶段统计 |
| `periods/daily-YYYY-MM-DD.json` | 发布日的各周期统计和计划结果 |
| `periods/weekly-YYYY-MM-DD.json` | 以周一日期命名的周报 |
| `summary.json` | 服务器最新主成绩、辅助周期及计划汇总 |
| `plans/`、`*Z.json` | Mac 的观察计划和原始快照 |

## Docker 部署

`collector` 采集并归档公开行情，`verifier` 负责核验，`web` 提供行情 API、页面和永久关注配置接口。三个容器使用同一个镜像，默认以 `10001:10001` 运行。默认配置见 [.env.example](.env.example)，如需自定义且还没有 `.env`，执行 `cp .env.example .env` 再编辑。

`MDH_ARCHIVE_INTERVAL` 是队列空闲时的归档间隔秒数，`MDH_ARCHIVE_BATCH` 是每批最大事件数。默认 5 秒和 10000 行。活跃币种较多时应监控 `archive.pendingRows`；持续增长表示磁盘或 CPU 写入速度不足。逐笔成交和盘口数据量远高于 K 线，生产部署应预留独立磁盘并对整个 `data/` 做快照备份，不能只备份 `market.sqlite3`。

### 从旧服务迁移

1. 确认旧服务对应的真实数据目录和所有者，暂停旧采集与核验服务，并防止它们随重启再次启动。停写后完整备份原 `data/`（包括 SQLite、可能存在的 WAL/SHM 文件、预测和报告）。
2. 在 `.env` 设置 `MDH_DATA_PATH=/home/deploy/market-data-hub/data`（替换为实际绝对路径），`MDH_UID` 和 `MDH_GID` 设为该目录所有者的非 root UID 和 GID。用 `ls -nd /home/deploy/market-data-hub/data` 检查权限，确保目录已存在、可读写。不要同时运行两套采集器。
3. 按快速启动或下方 GHCR 步骤启动服务，核对 K 线范围、预测记录和心跳。使用默认命名卷时，保持 Compose 项目名称不变。`docker compose down` 保留卷，**不要在生产环境执行 `down -v`**。重建容器不能替代数据备份。

### 服务检查

```sh
docker compose ps
docker compose logs --tail=100 collector verifier web
docker compose exec -T collector python3 -B health.py
curl --fail http://127.0.0.1:8080/healthz
```

`/healthz` 只表示 HTTP 服务可响应，不代表已设密。登录后打开 `/api/overview`，其中的 `services.collector.failed` 列出失败任务，`waiting` 表示交易所尚未发布该批统计，`restBackoff` 为限频剩余秒数；`archive` 提供待写行数、有效分片、行数、大小和最近错误。核验器心跳应小于 90 秒。`/api/overview?coverage=1` 提供覆盖统计，以及 `archive.storage` 和 `archive.compaction`。不要手工修改判分数据。

永久关注 API 与页面使用同一来源：`GET /api/watchlist`、`POST /api/watchlist`（JSON `{"symbol":"ADAUSDT"}`）以及 `DELETE /api/watchlist/ADAUSDT`。均需要管理员会话，写入还要求同源 `Origin` 并校验当前 USDT 永续合约。

登录后，`GET /api/symbols/BTCUSDT/candles?frame=15m&limit=400` 的 `candles` 仍只含已收盘记录；独立的 `live` 为当前柱或 `null`，另有 `serverTime`、`tickSize`、`delayed`、`gap`。时间为毫秒，`closeMs` 是周期结束前最后一毫秒。`GET /api/symbols/BTCUSDT/candles/stream?frame=15m` 使用同源 SSE，每 500ms 检查一次变化，发送最近两根收盘记录和当前柱，空闲时每 5 秒发送心跳。切换页面或退出登录会关闭推送。无需额外端口；如反向代理会缓冲响应，请对该路径关闭缓冲，并允许 `text/event-stream` 长连接。

[行情终端](docs/terminal.md)、研究和回放查询接口均为只读，需管理员登录。可在同源浏览器中访问，例如：

```text
GET /api/lens?symbol=BTCUSDT
GET /api/tape?symbol=BTCUSDT
GET /api/research?symbol=BTCUSDT&view=derivatives&hours=24
GET /api/workstation?symbol=BTCUSDT&hours=4
GET /api/workstation?symbols=BTCUSDT,ETHUSDT&hours=4
GET /api/alerts
GET /api/review?symbol=BTCUSDT&unit=1h&days=30&minimum=50
GET /api/replay?symbol=BTCUSDT&unit=1h&snapshotMs=<正式预测毫秒时间>&step=0
GET /api/lab?symbol=BTCUSDT&frame=5m&days=7&strategy=trend&hold=3&fee=4&slippage=2&oos=30
GET /api/radar
GET /api/review?symbol=BTCUSDT&unit=1h
GET /api/history?source=options&start=2026-07-01
GET /api/history?symbol=BTCUSDT&market=futures&frame=5m&start=2026-07-01&end=2026-07-03
GET /api/history?source=events&symbol=BTCUSDT&market=futures&kind=aggTrade&start=2026-07-01
```

`view` 可选 `derivatives`、`ratios`、`flow`、`liquidations`、`depth`、`basis`。历史查询默认返回 JSON，下一批传入本批的 `next` 作为 `cursor` 并保留原 `until`，直到 `next` 为 `null`。同一查询追加 `format=csv` 或 `format=parquet` 可下载该批，附加返回的 `snapshot` 可校验内容未变。原始归档只读当前索引中的有效分片，不读取未归档队列。官方镜像已含 PyArrow。

### 从 GitHub Container Registry 更新

推送到 `main` 或创建 `v*` 标签后，[GitHub Actions](.github/workflows/container.yml) 会先运行 Python、Go、Chrome 页面测试和 Compose 校验，再构建 Linux amd64/arm64 镜像并发布到 `ghcr.io/<owner>/<repo>`（全小写）。PR 仅测试和构建。仓库需允许 Actions 写入 Packages；不要提交 `data/`、`.env`、SSH 配置、密钥或本机二进制。发布镜像不会自动连接部署机。

服务器只需对应版本的 `compose.yaml` 和自己的 `.env`。设置镜像完整地址，例如：

```sh
MDH_IMAGE=ghcr.io/baoyuy/marketdatahub:latest
```

首次部署和后续更新使用相同命令。生产环境优先指定 `v*` 标签或 `sha-<短提交号>`，`latest` 跟随默认分支。若镜像版本更改了编排，请同步更新 `compose.yaml`，保留 `.env`。

```sh
docker compose pull --policy always
docker compose up -d --no-build --pull never --wait
docker compose ps
```

首次部署还要按下节设密；后续更新保留原来的卷，不必重复设置。回滚时把 `MDH_IMAGE` 改回上一次的固定版本，确认数据格式和内置登录兼容后重复上述命令。不要把不含登录的旧镜像直接接到公网反向代理。

发布正式版本时，在同一次推送中提交 `main` 和对应的 `vX.Y.Z` Git 标签（例如 `git push --atomic origin main refs/tags/v1.0.0`）。这样默认分支构建的 `latest` 和 `sha-<短提交号>` 也会显示该版本号，标签构建仅发布版本镜像。未打标签的新提交仍显示短提交号。

### 单管理员登录

仓库中的 [登录页](web/login.html)、[会话管理](admin.py) 和 [Web 路由](web.py) 一起进入镜像。本机和公网使用同一套认证。除 `/healthz`、`/login` 及其脚本和样式外，所有页面、行情和管理接口默认都需要登录。没有密码时显示部署提示，不允许访客注册或抢占账号。

1. 在不提交的 `.env` 中设置唯一用户名 `MDH_ADMIN_USER`（默认 `admin`，区分大小写）。公网部署请设置 `MDH_ADMIN_HOST=hub.example.com`，含非默认端口，不含协议或路径；设定后仅接受该 Host，容器内部健康检查除外。修改后重建 Web 使配置生效。
2. 首次设密或忘记密码时，运行 `docker compose exec web python3 -B admin.py set-password`，交互输入两次 12–128 个字符的密码。**不要将密码写进源码、命令行参数、`.env` 或镜像**。Web 仅在专用卷 `hub-admin` 保存加盐哈希（`/app/.mdh-admin/account/password`，权限 0600）。将此卷与 `.env` 一并私密备份。重建、更新和回退保留卷及账号；重置密码立即撤销原会话。
3. 保持 `MDH_WEB_BIND=127.0.0.1`。本机可用 HTTP 回环地址，公网使用专用 HTTPS 域名，按 [Nginx 反代示例](deploy/market-data-hub-web.conf) 转发给 Web。保留原 Host、Origin、Cookie 和 Set-Cookie，不缓存站点内容，不记录请求体或 Cookie。无需认证子请求、HTML 替换或独立登录进程。

登录会话仅存在 Web 内存中，最长 12 小时、最多 8 台设备，退出立即失效，重建 Web 后需要重新登录。60 秒内连续失败 6 次后短暂限流。需要由最终管理员自行设密时，可在空卷上用 `docker compose exec -T web python3 -B admin.py init` 从标准输入接收 32 位随机 Base64URL 首次登录码（由 24 个安全随机字节生成），通过私密渠道交付。首次登录必须同时设置新密码，登录码立即作废或 24 小时后过期。

若沿用原行情目录的非默认 UID/GID，请在首次设密前就设置好。Compose 为 Web 附加管理员卷初始化所需的组，首次设密时由当前 UID 创建权限 0700 的 `account/`，无需修改行情文件权限。之后保持 UID 不变。

### 从旧版迁移到内置登录

v1.0.0 和 v1.0.1 的镜像不带登录。第一次切换需要同时更新 Compose 和反向代理，**不要在旧更新器中直接点升级到内置登录版**。旧反代会移除 Cookie，导致新容器收不到登录会话。

1. 确认没有正在运行或待恢复的更新任务，先停旧更新器，备份行情、`.env`、旧登录目录、代理配置、受管更新状态和当前镜像摘要。保留旧登录保护直到新入口可用。若已有受管覆盖文件，按下文「退出托管」先移出并备份，否则旧摘要会覆盖新镜像。不要覆盖仍在运行的旧登录程序及其页面文件。
2. 换用含内置登录的新 `compose.yaml` 与配套镜像，保持原项目名、数据挂载、UID/GID 和端口。在 `.env` 中沿用旧 `.mdh-admin/site` 里的 `MDH_ADMIN_USER` 和 `MDH_ADMIN_HOST`。确认新镜像标签 `io.marketdatahub.auth=embedded-v1`。需要保留原账号时，在**空管理员卷**中一次性导入旧哈希，不需要查看或传递明文密码：

   ```sh
   docker compose run -T --rm --no-deps web python3 -B admin.py import-hash < .mdh-admin/password
   ```

   没有旧账号则改为 `docker compose run --rm --no-deps web python3 -B admin.py set-password`。
3. 在维护窗口内按手动部署步骤切换三个容器，不同时运行两套采集器。先在回环端口带正确 Host 检查新 Web：匿名 `/` 跳转 `/login`，`/api/overview` 和 `/api/version` 返回 401。再将原 HTTPS 入口替换为普通反代，检查 Nginx 配置并平滑重载。验证原账号登录、行情、退出和重新登录后才停用旧独立登录服务。若需退回旧镜像，必须先恢复原入口保护。
4. 需要一键更新时，再用配套的新更新器按下节初始化。若沿用无固定旧摘要的受管配置，核对新挂载和镜像，停更新器执行 `python3 -B updater.py approve-config` 后再启动。新版更新器拒绝切换到不含内置登录的旧镜像。

### 在线更新

启用下方更新器后，用唯一管理员账号登录，点击左上角「版本号 → 立即更新」直接执行，不需要第二个口令或确认。回退仍有一次确认。升级会重建容器，先备份再点击。未启用更新器时显示手动 Docker 步骤。不会定时自动安装。

官方镜像显示 `vX.Y.Z` 标签或 `sha-<短提交号>`。检查通道是本仓库 `main` 分支最近成功发布的 [container 构建](https://github.com/baoyuy/MarketDataHub/actions/workflows/container.yml)，不是任意 Git 标签或未完成的提交。只允许升级到当前提交的后继版本。官方构建打开页面时会向 GitHub 公共 API 检查版本（只发送仓库和版本信息）；普通检查缓存 10 分钟，手动刷新和失败重试间隔至少 2 分钟。网络异常或版本关系不明时不提供升级。源码、本地镜像、PR 和派生仓库构建只提供手动步骤。

**一次性设置**（可选，Linux 本机 Docker Engine、Compose v2.20+、Python 3.9+ 标准库）：

1. 使用有 Docker 权限的部署用户，保持原项目名、部署目录和数据挂载，先备份数据。将同一可信版本的 `compose.yaml`、`updater.py`、`atomic_file.py`、`releases.py` 放在部署目录，保留自己的 `.env`，将 `MDH_IMAGE` 设为上述带内置登录的官方 GHCR 镜像。仅支持本仓库标准三服务配置。不要设置 `COMPOSE_FILE`、使用额外 `-f` 或与其他自动更新器并用；已有自定义覆盖文件时请沿用手动部署。
2. 在部署目录执行以下命令。`init` 只执行一次，创建专用的 `compose.override.yaml` 和私有目录 `.mdh-updater/`，不会修改 `.env`。第一次更新前，镜像仍由 `.env` 指定。

   ```sh
   python3 -B updater.py init
   docker compose pull --policy always
   docker compose up -d --no-build --pull never --wait
   python3 -B updater.py serve
   ```

3. 最后一条命令需常驻宿主机。使用 systemd 时可改用[用户服务模板](deploy/market-data-hub-update.service)，默认部署路径为 `~/market-data-hub`。将模板放在 `~/.config/systemd/user/`，按实际路径修改，执行 `systemctl --user daemon-reload` 和 `systemctl --user enable --now market-data-hub-update.service`。确认该用户在退出登录后仍能运行用户服务。不要同时启动两份更新器。
4. 只有 Web 挂载 `.mdh-updater/run/`（只读），用于 Unix 套接字和随更新器启动轮换的内部凭据。浏览器只发送操作和目标版本。主机私有目录 `.mdh-updater/` 必须保持 0700，主机凭据 `token` 为 0600，不要挂载或提交。更新器不监听 TCP，**不要给 Web 挂载 Docker socket**。部署目录和主机端脚本只能由可信管理员写入。

**切换和回退**：主机独立核对内部凭据及成功构建，拉取官方镜像，核对内置登录标记和完整提交号并固定镜像摘要。拉取完成前原服务继续运行。之后 Compose 重建采集、核验、Web 并等候健康检查。Web 重建后用原账号重新登录，打开版本菜单查看结果；不要重复提交。重建期间可能漏掉无法回补的实时事件。切换失败时尝试恢复原镜像；「版本回退」最多保留三个此前部署过的版本。**回退只切换镜像，不还原数据库或归档。** 涉及不兼容数据迁移、Compose 文件或主机更新器自身的升级请手动处理。

**维护与故障处理**：

- 成功切换后 `compose.override.yaml` 中的摘要优先于 `.env` 的 `MDH_IMAGE`。保留该文件和 `.mdh-updater/`，不要手改或提交。更新器离线时，请先恢复其进程；仅改 `.env` 不能覆盖受管版本。退出托管时先确认没有进行中或待恢复任务，停止更新器，将当前固定镜像写到 `.env`，把这两个受管项移到部署目录外安全备份，再按手动步骤重建服务。
- 修改端口、UID/GID 等配置后，先停止更新器，检查 `docker compose config`，手动应用并确认三个服务正常，再用 `python3 -B updater.py approve-config` 确认新配置并重新启动更新器。更新器不会擅自覆盖已有改动。
- 若切换时主机断电或自动恢复也失败，请在部署机检查 `docker compose ps`、`docker compose logs --tail=100` 和更新器日志。停止更新器，恢复原配置并确认原镜像仍在本机，再执行 `python3 -B updater.py recover`。确认健康后重新启动更新器。不要使用 `down -v`。

实现依据与适用范围见[更新设计说明](docs/online-updates.md)。

## 测试与本地构建

源码开发和本机运行采集器需要 Python 3.11+、Go 1.24+、Node.js 20+ 和已安装的 Google Chrome。测试使用临时目录，不写正式台账。

```sh
python3 -m pip install -r requirements.txt -r skills/marketdatahub-analyst/requirements.txt
python3 -B -m unittest discover -s tests -v
go test ./...
go vet ./...
npm ci --ignore-scripts
npm test
docker compose config --quiet
docker build -t marketdatahub:local .
```

初次部署应等待采集器健康检查通过，再执行 `--draft`。私钥、SSH 配置、本机数据目录和测试样本均不进入镜像。原采集与核验 systemd 服务仅供迁移参考，新部署统一使用 Docker Compose，避免两套采集服务同时写入同一个数据库。可选的 `market-data-hub-update.service` 只管理更新，不运行采集器。
