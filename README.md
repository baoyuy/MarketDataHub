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
- **版本与更新**：点击左上角品牌下方的版本号，检查新镜像、查看对应的 GitHub 构建。启用[在线更新](#在线更新)后可确认升级或回退；未启用时显示手动 Docker 步骤。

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
- 高频原始事件先写入 `raw_events` 队列，归档成功后才删除。归档目录为 `data/archive/date=YYYY-MM-DD/market=<futures|spot>/kind=<事件>/part-*.parquet`，按 UTC 日期分区，使用 ZSTD 压缩；`archive_parts` 保存有效分片行数、大小和 SHA-256。重启会先恢复原批次，逐行核对后才能复用同名文件。
- 这里的“研究级全量”表示完整保存本程序实际收到的公开推送，并不等于交易所撮合引擎逐笔账本。币安聚合成交会合并同一撮合价格和方向的成交；强平流由交易所按约 1 秒提供最新快照；20 档盘口是周期快照，不是带连续 update ID 校验的全深度增量账本，因此不能用于交易所级订单簿重放。
- `bridge.py` 通过校验主机身份的 SSH 传输 gzip JSON，无额外监听端口。缓存过期或缺项时通过同一台服务器直取币安公开数据，返回 `via=herdr-kr` 和 `fallback` 原因。SSH 不可用会影响两条路径，主机身份异常时停止。不会用过期行情代替实时报价。

### v1.0.1：旧分片自动合并

**升级前先给整个数据卷做一致性快照或停写备份**，包含 SQLite、WAL、归档和其他数据。沿用原挂载与 Compose 配置，按[在线更新](#在线更新)或[手动更新](#从-github-container-registry-更新)更换镜像即可。不需要导出、重建索引或执行迁移脚本。首次启动会从旧索引初始化汇总；后台按 UTC 事件日、市场、事件类型分批合并**全部日期**的已登记小分片，包括今天和以后补到旧日期的数据。采集与写队列独立运行。

合并保持每个事件的十列原值和顺序，不抽样、不按重复键删行。仅在核对源文件、回读逐行比对、提交索引与清理清单、再次验证新文件后，才清理对应的原分片。正常会留下多个大分片、尚未满批的小分片和只有一份文件的分区。研究查询请以快照中的 `archive_parts` 为准，**不要直接扫描全部 Parquet 累加**，切换期间可能同时存在新旧文件。回退 v1.0.0 可继续读取和写入，不会还原原来的文件数量。

「系统状态」显示合并状态、累计减少分片数、校验行次、节省空间、按日期/币种/类型的用量、磁盘预警和剩余天数。币种占用是按分片内行数分摊的估算；重复率仅限已分析分片内部带键的记录。升级期间统计覆盖会逐步增加。详见[合并、校验与故障处理](docs/archive-compaction.md)。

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

`/healthz` 只表示 HTTP 服务可响应。`/api/overview` 中的 `services.collector.failed` 列出失败任务，`waiting` 表示交易所尚未发布该批统计，`restBackoff` 为限频剩余秒数；`archive` 提供待写行数、有效分片、行数、大小和最近错误。核验器心跳应小于 90 秒。`/api/overview?coverage=1` 提供覆盖统计，以及 `archive.storage` 和 `archive.compaction`。不要手工修改判分数据。

永久关注 API 与页面使用同一来源：`GET /api/watchlist`、`POST /api/watchlist`（JSON `{"symbol":"ADAUSDT"}`）以及 `DELETE /api/watchlist/ADAUSDT`。接口只接受同源请求并校验当前 USDT 永续合约，但不代替身份认证。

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

私有包需先在部署机用 `read:packages` 权限登录 `docker login ghcr.io`。回滚时把 `MDH_IMAGE` 改回上一次的固定版本，确认数据格式兼容后重复上述命令。镜像更新和回滚都不会清空数据卷。

发布正式版本时，在同一次推送中提交 `main` 和对应的 `vX.Y.Z` Git 标签（例如 `git push --atomic origin main refs/tags/v1.0.0`）。这样默认分支构建的 `latest` 和 `sha-<短提交号>` 也会显示该版本号，标签构建仅发布版本镜像。未打标签的新提交仍显示短提交号。

### 在线更新

**首次启用需要手动部署一次带版本菜单的新镜像。** 之后使用左上角的「版本号 → 立即更新」，输入独立更新口令并确认。只检查版本不需要口令、GitHub 账号或部署机权限。不会定时自动安装。

官方镜像显示 `vX.Y.Z` 标签或 `sha-<短提交号>`。检查通道是本仓库 `main` 分支最近成功发布的 [container 构建](https://github.com/baoyuy/MarketDataHub/actions/workflows/container.yml)，不是任意 Git 标签或未完成的提交。只允许升级到当前提交的后继版本。官方构建打开页面时会向 GitHub 公共 API 检查版本（只发送仓库和版本信息）；普通检查缓存 10 分钟，手动刷新和失败重试间隔至少 2 分钟。网络异常或版本关系不明时不提供升级。源码、本地镜像、PR 和派生仓库构建只提供手动步骤。

**一次性设置**（可选，Linux 本机 Docker Engine、Compose v2.20+、Python 3.9+ 标准库）：

1. 使用有 Docker 权限的部署用户，保持原项目名、部署目录和数据挂载，先备份数据。将同一可信版本的 `compose.yaml`、`updater.py`、`releases.py` 放在部署目录，保留自己的 `.env`，将 `MDH_IMAGE` 设为上述官方 GHCR 镜像。仅支持本仓库标准三服务配置。不要设置 `COMPOSE_FILE`、使用额外 `-f` 或与其他自动更新器并用；已有自定义覆盖文件时请沿用手动部署。
2. 在部署目录执行以下命令。`init` 只执行一次，创建专用的 `compose.override.yaml` 和私有目录 `.mdh-updater/`，不会修改 `.env`。第一次更新前，镜像仍由 `.env` 指定。

   ```sh
   python3 -B updater.py init
   docker compose pull --policy always
   docker compose up -d --no-build --pull never --wait
   python3 -B updater.py serve
   ```

3. 最后一条命令需常驻宿主机。使用 systemd 时可改用[用户服务模板](deploy/market-data-hub-update.service)，默认部署路径为 `~/market-data-hub`。将模板放在 `~/.config/systemd/user/`，按实际路径修改，执行 `systemctl --user daemon-reload` 和 `systemctl --user enable --now market-data-hub-update.service`。确认该用户在退出登录后仍能运行用户服务。不要同时启动两份更新器。
4. 在部署机安全地查看 `.mdh-updater/token`，按管理员密码保管，勿提交、粘贴在 URL 或写入代理日志。通过 SSH 隧道访问 `http://127.0.0.1:8080`，或使用带登录认证的 HTTPS 反向代理。代理须保留原始 `Origin`、`Host`（含非默认端口，Nginx 可用 `proxy_set_header Host $http_host;`）及 `X-MDH-Token`。页面不保存口令。更新器不监听 TCP；只有 Web 挂载专用的只读 Unix 套接字目录，**不要给 Web 挂载 Docker socket**。部署目录和主机端脚本只能由可信管理员写入。

**切换和回退**：主机独立核对口令及成功构建，拉取官方镜像，核对完整提交号并固定镜像摘要。拉取完成前原服务继续运行。之后 Compose 重建采集、核验、Web 并等候健康检查，页面自动重连。重建期间可能漏掉无法回补的实时事件。切换失败时尝试恢复原镜像；「版本回退」仅提供最近最多三个通过此更新器部署过的旧版本。**回退只切换镜像，不还原数据库或归档。** 涉及不兼容数据迁移、Compose 文件或主机更新器自身的升级请手动处理。

**维护与故障处理**：

- 成功切换后 `compose.override.yaml` 中的摘要优先于 `.env` 的 `MDH_IMAGE`。保留该文件和 `.mdh-updater/`，不要手改或提交。更新器离线时，请先恢复其进程；仅改 `.env` 不能覆盖受管版本。退出托管时先确认没有进行中或待恢复任务，停止更新器，将当前固定镜像写到 `.env`，把这两个受管项移到部署目录外安全备份，再按手动步骤重建服务。
- 修改端口、UID/GID 等配置后，先停止更新器，检查 `docker compose config`，手动应用并确认三个服务正常，再用 `python3 -B updater.py approve-config` 确认新配置并重新启动更新器。更新器不会擅自覆盖已有改动。
- 若切换时主机断电或自动恢复也失败，请在部署机检查 `docker compose ps`、`docker compose logs --tail=100` 和更新器日志。停止更新器，恢复原配置并确认原镜像仍在本机，再执行 `python3 -B updater.py recover`。确认健康后重新启动更新器。不要使用 `down -v`。

实现依据与适用范围见[更新设计说明](docs/online-updates.md)。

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

初次部署应等待采集器健康检查通过，再执行 `--draft`。私钥、SSH 配置、本机数据目录和测试样本均不进入镜像。原采集与核验 systemd 服务仅供迁移参考，新部署统一使用 Docker Compose，避免两套采集服务同时写入同一个数据库。可选的 `market-data-hub-update.service` 只管理更新，不运行采集器。
