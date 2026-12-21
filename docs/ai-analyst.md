# 本机 Codex 与 AI 研究中心

服务器采集、归档和核验行情。Mac 上的 Codex 通过 [marketdatahub-analyst](../skills/marketdatahub-analyst/SKILL.md) 读取数据、解释证据。**问行情只生成本机草稿；明确要求发布后，前端才会出现报告。** 服务器不运行模型，也不接收模型密钥，不会自动发预测或下单。无需给 Codex 管理员密码、SSH 或 Docker 权限。

## 第一次接入

1. 服务端需运行包含「AI 研究」的镜像。按[部署说明](../README.md#docker-部署)保留行情卷和管理员卷，更新前备份。原有 `collector`、`web`、`verifier` 共同使用新版镜像即可，不增加服务或端口。采集器在启动时为原库增建研究表，不搬动旧归档和原预测台账。远程使用 HTTPS，反代保留原域名并转发 `Authorization`，不要记录认证头。
2. 在 Mac 的仓库根目录执行下面的安装命令。若已安装，跳过此步；若同名路径指向别处，先核对，不要覆盖。软链接依赖本机仓库路径，移动仓库后需重新确认。新开一个 Codex 会话加载 Skill。

   ```sh
   mkdir -p "$HOME/.codex/skills"
   if [ ! -e "$HOME/.codex/skills/marketdatahub-analyst" ] && [ ! -L "$HOME/.codex/skills/marketdatahub-analyst" ]; then
     ln -s "$PWD/skills/marketdatahub-analyst" "$HOME/.codex/skills/marketdatahub-analyst"
   fi
   ```

3. 用管理员账号进入「AI 研究 → 本地接入 → 生成凭据」。凭据只显示一次，关闭或 60 秒后清空显示，并非 60 秒后失效。若已复制，使用后请清理剪贴板。**不要把凭据发到聊天、粘在命令行或放进仓库。**
4. 在 Mac 交互式终端运行页面提供的配置命令，按提示粘贴凭据并回车，输入不回显。下面的域名只是示例，必须换成生成凭据时的站点来源，不含路径。仅本机回环地址允许 HTTP。第二条命令只读检查连接；首次没有报告时 `issued` 为 0。

   ```sh
   python3 "$HOME/.codex/skills/marketdatahub-analyst/scripts/mdh.py" configure https://hub.example
   python3 "$HOME/.codex/skills/marketdatahub-analyst/scripts/mdh.py" evaluation
   ```

在线命令只需本机 Python 3.9+ 标准库。**不必先下载历史库**。要完全离线读 Parquet，另用 Python 3.11+ 安装本机 DuckDB，见[日归档和多日离线研究](ai-archive.md)。

## 在 Codex 里怎么问

- `$marketdatahub-analyst 扫描关注池，按近 1 小时净主动买额排序，找出价格和持仓量背离的合约。`
- `$marketdatahub-analyst 分析 BTC，解释资金流、盘口、关键价位、反证和失效条件，附最近 30 天 15m 趋势回测，先不要发布。`
- `$marketdatahub-analyst 确认把刚才那份 BTC 解读和回测发布到 AI 研究中心。`
- `$marketdatahub-analyst 复盘 ETH 最近五次错判，逐一核对当时证据和到期收盘，分开列出事实与推测。`
- `$marketdatahub-analyst 只用本机已同步的日归档，检查昨日 BTC 主动成交的缺号和冲突，不联网。`

要分析其他合约，请在「系统管理」同时关注目标合约和 `BTCUSDT`。若行情积累不足、收盘不连续、报价过期或校时异常，先查看缺项和数据质量。无法可靠生成预测时只提供观察，不能发布。脚本不会自动增加关注。

## 从草稿到复盘

在仓库的 `skills/marketdatahub-analyst/scripts` 目录可以直接运行以下命令。它们输出 JSON，均不发布。更多示例见[命令速查](../skills/marketdatahub-analyst/references/research.md)和[研究指标与时间口径](ai-market.md)。

```sh
python3 mdh.py scan --sort net1h
python3 mdh.py quality BTC --hours 24
python3 mdh.py analyze BTC --backtest --days 30 --frame 15m --strategy trend
python3 mdh.py reports BTC --limit 10
python3 mdh.py review BTC --errors
python3 mdh.py evaluation BTC
```

**草稿。** `analyze` 返回 `snapshotId` 和规则草稿。Codex 根据这份快照解释主张、反证、失效条件和风险，不能改写价格、方向、分值、核验时间或回测结果。希望附回测时，需在分析之初指定 `--backtest`，先完成同一合约的固定规则回测，再取快照。服务端记录样本外结果、成本、缺口和输入指纹；本机自定义 `study` 不能替代这个结果。

**发布。** 让 Codex 在授权后按[提交协议](../skills/marketdatahub-analyst/references/publish.md)回传解读。直接用 `analyze BTC --publish` 发布的是「本地规则」原稿，不是 Codex 解读。快照最多有效 5 分钟，回测引用最多有效 30 分钟。Web 进程只保留最近 128 个临时引用，重启或被挤出后需重新分析。每个合约同一到期时刻只允许一份报告；报告和核验结果保存后不能改写。

**重试。** 如果发布途中断线，先用 `reports BTC` 核对。用 `python3 mdh.py publish BTC --snapshot 原编号` 可重发本机已经保存的那次请求，`duplicate=true` 代表先前已成功。只对确实发起过提交的原编号这样重试；首次不带解读提交会发布规则原稿。不要为重试改用新快照。

**看图。** 行情终端显示当前合约最近的研究报告。「AI 研究」可按币种筛选历史和错判、查看原始证据与回测、复制报告。选择「回看快照」或「回看到期」时，主图定位到对应的已收盘 5m K 线并标出报告价位。快照时刻可能在两次收盘之间。历史 K 线可能已修订，以报告保存的证据、原始数值和核验价为准。

## 到期核验怎么算

- 计分对象是原 NOFX 规则的 **1 小时主方向**，不是模型自由撰写的文字。15m 和 4h 仅作辅助。按快照时间向上对齐到 5 分钟边界，再加 1 小时。例如北京时间 10:02:10 取数、10:04 发布，到期是 11:05。用那根 5m 线的收盘价判定，严格高于上界为上涨，严格低于下界为下跌，含边界为震荡。盘中触及支撑或压力不算命中。
- `verifier` 等待已确认的收盘价并检查同一时刻其他周期是否冲突。到期后仍无证据则标为「到期缺证」并重试。已取消关注的合约从到期后 1 分钟起、仍在关注的合约从到期后 15 分钟起，可通过币安公开历史接口补查指定收盘，每轮最多一次。补查不重开订阅，不覆盖冲突证据，不写回行情库。Mac 关机不影响已经发布的报告核验。
- 命中率只以已核验的发布记录为分母。待核验和到期缺证单列；零样本不报百分比。非重叠口径对每个合约按到期先后保留第一份已核验报告，之后只取快照时间不早于前一次保留报告到期点的记录。列表的错判筛选不改变统计分母。原「预测核验」台账不参与计算。
- 选择发布会造成样本偏差。规则支持度不是概率，方向命中率也不是交易胜率。服务端固定策略回测计入手续费、滑点和已观测资金费；本机 `study` 仅计手续费与滑点。两者都不是实盘收益或获利保证。

## 权限与本机数据

管理员通过登录会话生成、更换和撤销唯一研究凭据。服务端只在 Web 专属管理员卷保留其摘要及绑定信息。更换凭据、重设管理员密码后旧凭据失效；撤销不会删除已发布报告。若地址不匹配、旧凭据丢失或泄露，应在正确站点撤销并重新绑定。

持有凭据的客户端可读取关注池研究数据、历史报告和**整日已登记的原始归档**（含已移除的币种），并可提交新报告；不能修改关注、账户、更新或部署配置。勿把它当作纯只读凭据。归档同步默认不运行，先用 `sync-day yesterday --dry-run` 看下载量，再决定是否同步。归档按 UTC 事件日组织，前端显示北京时间。

本机配置在 `~/.config/marketdatahub/analyst.json`（权限 `0600`，可用 `MDH_ANALYST_CONFIG` 指定路径），通过连接验证后才写入。草稿、原请求和回执按站点与合约分开存放在 `~/.local/share/marketdatahub/drafts/`（可用 `MDH_ANALYST_HOME` 改父目录）。这些文件不写入凭据，但可能含研究内容，请放在个人目录。日镜像另用 `--root` 指定路径。备份服务器时应同时保护行情卷里的报告、管理员卷和本机研究文件；Parquet 镜像不是完整备份。
