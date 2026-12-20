# 行情备份与恢复演练

`backup.py` 创建可独立恢复的行情快照。**默认不启用**，启用后默认全量；v1.5.0 起可选择增量。两种模式都创建完整 SQLite 和预测台账，增量模式在备份盘内复用未变化的 Parquet。不会自动删除历史备份。请将目标放在独立备份盘，预留快照、临时空间和至少 1 GiB 余量，并自行安排保留策略和异地副本。工具检查源目录和目标目录相互独立，不等于确认了物理盘隔离；单盘内另一目录不能防止整盘损坏。

v1.7.0 的[在线巡检与单分片提取](storage.md)可定位异常文件，并从快照单独提取到新目录。另可选[冷副本](cold-storage.md)保留独立的归档副本。两者均不能代替这里的整卷备份和恢复演练。

## 备份范围和一致性

- v1.3.1 起先检查接收缓冲，再固定行情库快照。如已有未确认批次，短暂等待，仍未提交则中止本次备份。检查之后新收到的批次属于后续快照。手工停写备份和迁移仍需保留整个行情卷，包括 `stream-spool.sqlite3` 及其日志。
- SQLite 通过只读 WAL 事务和 `Connection.backup()` 获取同一时刻的数据库，包括 K 线、序列、关注配置、待写队列、已登记分片索引和未完成的归档/合并意图。数据库复制结束即释放读事务，避免在复制整个归档期间阻止 WAL 回收。
- 只按快照的 `archive_parts` 复制活动分片，不扫描全部目录。复制期间持有合并共享锁，**暂停分片合并，不暂停行情采集或队列归档**。若归档正在提交，快照里要么是待写的队列记录，要么是已登记的分片。已发布但未登记的临时输出不另拷，恢复后由原有恢复逻辑重放。大库复制期间留意原盘 WAL、分片数和磁盘 I/O。
- 台账限于 `klines/<币种>/` 内符合项目命名的预测、核验、日报周报、汇总、计划和历史 JSON 快照。固定数据库读视图前后核对文件清单、文件身份、修改时间和大小，期间若有变动会中止，请重试。固定读视图后新增的数据属于下次备份。采集、核验心跳文件不作为恢复依据。
- 不包含管理员卷、`.env`、SSH 文件、消息推送凭据、更新器状态、代理和编排文件。请单独私密备份这些部署资料；不要将它们放进行情数据库或预测台账。
- 发布前核对数据库完整性、入队意图、分片 SHA-256、Parquet 内容和索引计数、台账清单；临时目录与最终副本同盘，校验通过才改名。复制、恢复均拒绝覆盖已有目录，拒绝目标位于源内以及符号链接。只从可信备份恢复；文件摘要用于发现意外损坏，不是备份来源签名。

## 在现有 Docker Compose 部署上运行

以下操作均在部署目录执行，保留当前项目名、挂载、镜像和 UID/GID。示例 `/srv/mdh-backups` 和 `/srv/mdh-recovery` 是宿主机上**预先创建**的两个独立目录，需由镜像运行用户（默认 `10001:10001`）读写，建议权限 `0700`。先换成实际路径；使用支持 POSIX 文件锁、目录 `fsync` 和原子重命名的本地文件系统。不要挂载整个部署目录，也不要使用符号链接。

单次备份到新目录 `before-update`，成功后打印包含分片数量和待写行数的 JSON：

```sh
docker compose run --rm --no-deps --pull never -v /srv/mdh-backups:/backups collector python3 -B backup.py create /backups/before-update
```

这里 `run` 覆盖了采集器的默认命令，只运行备份工具，不会启动第二套采集器。命令要求当前镜像已包含 `backup.py`；从不含此工具的旧版本首次升级前，请按[旧版说明](archive-compaction.md#从-v100-升级)做整卷一致性快照或停写备份。

## 增量快照与运维操作

**受管一键更新部署不要改挂载**。宿主更新器严格核对原三服务和挂载，额外备份盘不符合受管配置。该部署仍在「系统状态」查看运行与定时备份结果，使用下方一次性任务或宿主机 cron；不用为升级手改配置。自管部署才使用常驻 `collector` 的备份盘和页面控制。Web 进程不挂备份盘，`/api/maintenance` 仅向采集器提交白名单任务，不能传路径或执行在线覆盖恢复。

同一时间只接受一个手动任务，空闲时约每 5 秒检查；定时和手动串行。重启时对未完成的手动任务标记结果待核对，不在恢复副本上自动重放。已完成的手动创建会反映在更新前检查，不替代定时任务；单纯校验或演练不更新快照创建时间。定时按开始时的 UTC 日去重，发布后中断只认领与该任务标识匹配且重新完整校验通过的当日快照。

```sh
# UTC 当日快照；首次没有可复用快照时，自动完整复制
docker compose run --rm --no-deps --pull never -v /srv/mdh-backups:/backups collector python3 -B backup.py daily /backups --incremental

# 列出最近 30 份受管快照（只查清单，不代替校验）
docker compose run --rm --no-deps --pull never -v /srv/mdh-backups:/backups:ro collector python3 -B backup.py list /backups

# 从 list 选择实际名称，临时恢复并校验，不切换线上卷
docker compose run --rm --no-deps --pull never -v /srv/mdh-backups:/backups collector python3 -B backup.py drill /backups 2026-12-20
```

- `create /backups/<新目录> --incremental` 也可单独运行。自动查找复用来源和运维列表只识别 `YYYY-MM-DD`（含旧版）和 `YYYY-MM-DD-<毫秒>` 格式的目录，不识别散放文件、任意路径、软链接或无效清单。自定义名称如 `before-update` 仍可通过原 CLI `verify`、`restore` 处理。
- 以最近一份受管快照为候选，先完整校验。仅当归档路径、字节数、校验值均相同且原盘校验也通过时，才从**备份盘上一份快照**硬链接不变分片；不与行情卷硬链接。新分片、重写合并的分片仍然复制。若最近一份快照校验不通过或备份盘不支持硬链接，保留所有旧数据、停止本次增量，请排查后改用全量。备份盘需要支持目录 `flock`，同一目录不允许并发创建或演练。
- 每份快照有完整清单，不需从第一天顺序恢复。硬链接节省写入和空间，不省去完整校验的读取成本。**不能原地编辑快照内文件**：同一物理文件损坏会影响引用它的多份快照；另存异地副本。清单中 `reusedParts`、`reusedBytes` 为该次复用的分片数和逻辑字节，`copiedBytes` 为新复制的 Parquet 字节，均不含数据库、台账和文件系统开销。实际恢复和演练仍需完整副本空间。
- 允许前端发起全量、增量、校验和恢复演练的前提是 `collector` 挂载了独立备份盘并设置 `MDH_BACKUP_DIR`，仅在宿主机另行运行一次性备份命令或 cron 不会给常驻采集器增加挂载。手动创建用毫秒后缀，避免与当天定时任务重名。演练只向备份盘内新建的临时目录恢复，核验后清理该临时副本，不会恢复到线上。没有前端删除、覆盖恢复、任意选择磁盘路径的操作。

## 可选：每天自动备份

现有一键更新部署无需更改 Compose。可在有权限的宿主机用户的 crontab 中加入一条任务，例如下例每天按**宿主机时区** 03:17 运行。请按实际部署目录及 Docker 程序位置替换；若部署依赖自定义 Compose 项目名，定时任务必须使用同一项目名和环境。不要并行启用多种调度方式。

```cron
17 3 * * * cd /srv/market-data-hub && /usr/bin/docker compose run --rm -T --no-deps --pull never -v /srv/mdh-backups:/backups collector python3 -B backup.py daily /backups
```

`daily` 按执行时的 **UTC 日期**创建 `/backups/YYYY-MM-DD/`，若当天目录已存在会拒绝覆盖。每日任务在行情卷写入不含密钥的 `.backup-status.json`，供系统状态页展示；失败或超过 48 小时未更新状态会告警。`create`、`verify`、`restore` 不复用每日任务状态。失败后先查任务日志、剩余空间和权限；进程被强制终止可能遗留 `.mdh-snapshot-*` 或 `.mdh-drill-*` 暂存目录，不能当作可恢复副本。不要为重试直接删除旧备份。

自行管理编排的部署也可只给 `collector` 挂载独立备份盘并设置容器环境变量 `MDH_BACKUP_DIR=/backups`。`MDH_BACKUP_MODE=full` 为默认全量，`incremental` 为增量，`manual` 只启用手动管理。已持久保存的前端模式优先。采集器按 UTC 日期检查是否已有当天成功记录，失败后约一小时重试；模式变更至多等待约一分钟生效，不会中断正在执行的作业。标准 Compose 不会自动透传该变量；启用受管更新的服务器如不需要前端备份管理，请优先使用上面的宿主机定时任务（增量时在命令末尾加 `--incremental`）。

## 校验和恢复演练

仅挂载只读备份和独立演练目录，不挂生产行情卷。此处示例使用 `v1.5.0`；实际应指定与备份兼容的固定镜像，提前在宿主机拉取。将 `before-update` 替换为需要核对的快照目录名；`/srv/mdh-recovery/test-data` 必须尚不存在。

```sh
docker run --rm --network none --read-only --tmpfs /tmp:size=64m \
  -v /srv/mdh-backups:/backups:ro \
  ghcr.io/baoyuy/marketdatahub:v1.5.0 python3 -B backup.py verify /backups/before-update

docker run --rm --network none --read-only --tmpfs /tmp:size=64m \
  -v /srv/mdh-backups:/backups:ro -v /srv/mdh-recovery:/restore \
  ghcr.io/baoyuy/marketdatahub:v1.5.0 python3 -B backup.py restore /backups/before-update /restore/test-data
```

若使用不同 UID/GID，给上面 `docker run` 命令增加对应的 `--user UID:GID`。恢复会先校验原快照，再复制到新目录并重新核对。对比返回的 `counts.archivedRows`、`counts.pendingRows`、`counts.parts` 和 `counts.sizeBytes`，按需核验预测文件及关注配置。工具不会改写当前部署、切卷或启动采集。确需切换时先停写并保留原卷，确认管理员卷、部署参数、目录所有者和受管更新配置后再操作；旧快照不会包含备份后新增的事件。**镜像回退不等于数据恢复。**
