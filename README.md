# MarketDataHub

独立的币安 USDT 永续研究级行情采集、按日 Parquet 归档、预测核验与 Web 仪表盘。服务器通过 Docker 持续采集合约和现货公开行情并核验已同步的预测，Mac 上的 Codex Skill 按需分析。项目不需要交易所密钥，不接入交易或模拟账户。

## 快速启动

在仓库根目录执行以下命令。需要 Docker Engine 24+ 及 Docker Compose v2.20+；仅使用行情看板无需配置 SSH、Python 或 Node.js。

```sh
docker compose build collector
docker compose up -d --no-build --pull never
docker compose ps
```

打开 [http://127.0.0.1:8080](http://127.0.0.1:8080)。首次启动需要等待公开行情回补。采集器需要能访问币安的合约和现货 REST、WebSocket 服务。部署到远端时，在本机用 `ssh -N -L 8080:127.0.0.1:8080 deploy@your-server` 建立隧道后再打开以上地址。

默认使用独立的 Docker 命名卷 `hub-data`，不接触仓库里的 `data/`。**已有 systemd 数据的服务器，请先阅读下方迁移步骤。** [Docker 部署与更新](#docker-部署)包含拉取 GHCR 镜像、保留数据及回滚说明。

## Web 仪表盘

- **行情总览**：点击合约名或搜索图标切换币种。在 5m、15m、1h、4h、日线间切换，可缩放、拖动、展开图表、查看十字线读数、均线和成交量。价格栏是最新报价，图表只使用已收盘 K 线。盘口支持买卖双边和单边视图。
- **预测核验**：最近十条正式预测、三个周期的成绩和到期状态。规则估计与历史准确率分开显示，未核验的预测不计入准确率。没有正式预测时，首页展示各周期最近一根已收盘 K 线的涨跌幅。
- **系统状态**：查看采集与核验心跳、失败任务、SQLite 文件大小、Parquet 归档量和各周期覆盖。可在页面永久新增或移除关注合约，保存后采集器会自动重连，无需重启容器。行情每 15 秒刷新，时间为北京时间。

页面支持深浅主题及手机布局，图表使用 [TradingView Lightweight Charts™](https://www.tradingview.com/)，脚本随镜像提供，不依赖外部 CDN。Web 只写永久关注配置，不生成或修改预测和行情记录；未挂载数据库时仍可浏览本地历史快照。页面本身没有身份认证，默认只绑定宿主机回环地址；对外提供访问时必须通过带认证和 HTTPS 的反向代理，否则任何能访问页面的人都可以修改关注列表。

只在本机浏览已有快照（不启动行情采集）：

```sh
npm ci --ignore-scripts
python3 -B web.py
```

## 可选：本机分析与预测同步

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

- `cmd/stream` 用 Go 维持合约和现货 WebSocket，以 250ms 批次透传所有已收到的事件，不再按秒覆盖同类事件。`collector.py` 监督进程，定时请求 REST、补齐缺口、计算技术指标，并将原始事件写入耐久队列。`storage.py` 管理 SQLite WAL、永久关注和归档索引，`archive.py` 写 Parquet。
- 首次初始化默认永久关注 BTC、ETH、SOL、XRP、DOGE、BNB。此后以系统状态页中的配置为准，最多 32 个；容器重建或更新不会恢复已移除的默认项。其他币种第一次正式读取时仍可申请 24 小时临时关注，临时关注最多 12 个且受总数 32 个限制。
- 合约保存 1m、5m、15m、1h、4h、1d，现货保存 1m 和 5m。初次回补最多 400 根，现货 5m 为 60 根，随后增量追加。仅接受推送中明确收盘的分钟线或已确认下一根开始的 REST 数据。存在缺口、收盘冲突或交易所时钟偏差超过 3 秒时拒用异常快照。
- 合约原始归档包括聚合成交、20 档盘口、最优买卖价、24h ticker、标记价、1m K 线和强平快照；现货原始归档包括聚合成交、20 档盘口、最优买卖价、24h ticker 和 1m K 线。REST 回补的已收盘 K 线、OI、多空比、主动买卖比、资金费结算和其他序列也进入日归档。原始交易所 JSON 完整保留，并附加接收时间、市场、事件类型和内部序号。
- 实时持仓量约每 7 至 8 秒请求一次，以交易所更新时间为准。历史持仓和多空比按 5 分钟窗口增量更新。主动买卖比使用窗口开始时间。资金费率随标记价格更新，实际结算记录另行获取。公告仅覆盖币安近期发布的标题。
- 盘口前十档摘要按 5 秒或 15 秒采样并保留 7 天，实时持仓量采样保留 90 天，全市场摘要保留 30 天。已收盘 K 线、5 分钟衍生品统计、资金费结算、正式预测和核验报告持续积累。建议定期检查磁盘和备份。
- 高频原始事件先写入 `raw_events` 队列，归档成功后才删除。归档目录为 `data/archive/date=YYYY-MM-DD/market=<futures|spot>/kind=<事件>/part-*.parquet`，按 UTC 日期分区，使用 ZSTD 压缩；`archive_parts` 保存分片行数、大小和 SHA-256。进程在写文件或登记索引之间崩溃时会复用同名分片，避免直接丢队列数据。
- 这里的“研究级全量”表示完整保存本程序实际收到的公开推送，并不等于交易所撮合引擎逐笔账本。币安聚合成交会合并同一撮合价格和方向的成交；强平流由交易所按约 1 秒提供最新快照；20 档盘口是周期快照，不是带连续 update ID 校验的全深度增量账本，因此不能用于交易所级订单簿重放。
- `bridge.py` 通过校验主机身份的 SSH 传输 gzip JSON，无额外监听端口。缓存过期或缺项时通过同一台服务器直取币安公开数据，返回 `via=herdr-kr` 和 `fallback` 原因。SSH 不可用会影响两条路径，主机身份异常时停止。不会用过期行情代替实时报价。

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
curl --fail http://127.0.0.1:8080/api/overview
```

`/healthz` 只表示 HTTP 服务可响应。`/api/overview` 中的 `services.collector.failed` 列出失败任务，`waiting` 表示交易所尚未发布该批统计，`restBackoff` 为限频剩余秒数；`archive` 提供待写行数、累计分片、行数、大小和最近错误。核验器心跳应小于 90 秒。`/api/overview?coverage=1` 提供覆盖统计。不要手工修改判分数据。

永久关注 API 与页面使用同一来源：`GET /api/watchlist`、`POST /api/watchlist`（JSON `{"symbol":"ADAUSDT"}`）以及 `DELETE /api/watchlist/ADAUSDT`。接口只接受同源请求并校验当前 USDT 永续合约，但不代替身份认证。

### 从 GitHub Container Registry 更新

推送到 `main` 或创建 `v*` 标签后，[GitHub Actions](.github/workflows/container.yml) 会先运行 Python、Go、Chrome 页面测试和 Compose 校验，再构建 Linux amd64/arm64 镜像并发布到 `ghcr.io/<owner>/<repo>`（全小写）。PR 仅测试和构建。仓库需允许 Actions 写入 Packages；不要提交 `data/`、`.env`、SSH 配置、密钥或本机二进制。发布镜像不会自动连接部署机。

服务器只需对应版本的 `compose.yaml` 和自己的 `.env`。设置镜像完整地址，例如：

```sh
MDH_IMAGE=ghcr.io/example/marketdatahub:latest
```

首次部署和后续更新使用相同命令。生产环境优先指定 `v*` 标签或 `sha-<短提交号>`，`latest` 跟随默认分支。若镜像版本更改了编排，请同步更新 `compose.yaml`，保留 `.env`。

```sh
docker compose pull --policy always
docker compose up -d --no-build --pull never --wait
docker compose ps
```

私有包需先在部署机用 `read:packages` 权限登录 `docker login ghcr.io`。回滚时把 `MDH_IMAGE` 改回上一次的固定版本，确认数据格式兼容后重复上述命令。镜像更新和回滚都不会清空数据卷。

## 测试与本地构建

源码开发和本机运行采集器需要 Python 3.11+、Go 1.24+、Node.js 20+ 和已安装的 Google Chrome。测试使用临时目录，不写正式台账。

```sh
python3 -m pip install -r requirements.txt
python3 -B -m unittest discover -s tests -v
go test ./...
go vet ./...
npm ci --ignore-scripts
npm test
docker compose config --quiet
docker build -t marketdatahub:local .
```

初次部署应等待采集器健康检查通过，再执行 `--draft`。私钥、SSH 配置、本机数据目录和测试样本均不进入镜像。原 `deploy/*.service` 仅为旧 systemd 部署迁移时参考，新部署统一使用 Docker Compose，避免两套采集服务同时写入同一个数据库。
