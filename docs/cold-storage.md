# 冷副本：独立磁盘或私有 S3

v1.7.0 起可把已登记的 Parquet 分片复制到另一块盘或 S3。**默认关闭，不搬走、删除或改写原片，不会释放行情盘空间。** 这是文件级冗余，不是整站备份：不含数据库、待写队列、预测台账和管理员资料。务必继续做[独立行情快照](backups.md)，单片提取需要可信的 `archive_parts` 索引。

在实际部署目录运行以下一次性命令。`docker compose run` 沿用现有项目名、行情卷和镜像，只替换进程；不会启动第二套采集器。受管一键更新部署**不改常驻 Compose**，也不向 Web 容器提供磁盘或云凭据。必须先更新到包含 `cold_storage.py` 的镜像。

## 首次复制到独立盘

预先挂载 `/srv/mdh-cold`，另准备 `/srv/mdh-recovery` 用于演练。改成实际目录，确认挂载点、物理隔离和可用空间，目录属主与容器 UID/GID 一致（默认 `10001:10001`，建议 `0700`）。目标不能在行情目录内，反过来也不行；不能用符号链接或同一批文件的硬链接。程序在容器内检查目录和文件，无法识别宿主机任意别名挂载。请用支持 `flock`、硬链接和目录 `fsync` 的本地盘；写入须额外保留 1 GiB。

```sh
docker compose run --rm -T --no-deps --pull never -v /srv/mdh-cold:/cold \
  collector python3 -B cold_storage.py sync /cold --limit 128
```

- 默认按 **UTC 事件日**选择 90 天前及更早的分片。测试新部署可以加 `--start 2026-12-17 --end 2026-12-18`，换成有数据的日期；两端均包含，显式 `--end` 可选温、热层。只给 `--start` 时，结束日仍是 90 天前。
- 每次最多处理 `--limit` 片，默认 128，可选 1–1024。`partial` 是正常退出，重复相同命令继续；`done` 表示本轮已走到索引末尾，**不是**同一时刻的全量快照。下次从头复核，也会补到上轮游标之前的新分片或合并产物。按目标和所请求日期范围分别保存断点，默认截止日跨 UTC 零点顺延。更换目录、挂载设备或日期范围可能从头核验。没有符合条件的分片时，`done` 且计数为零。
- 「系统状态」和命令结果中 `copied` 是本次写入并回读通过的片数，`reused` 是已存在且重新核对通过的片数，`bytes` 为两者合计的原始文件字节数，不是节省空间或实际网络流量。状态不显示路径、桶名、端点或密钥。同步期间 `running` 超过 24 小时没有进度时页面显示 `error`，请检查进程；手动重跑会从上次确认位置继续。
- 需要定时执行时，宿主机 crontab 可参考下例。仅当 `/srv/mdh-cold` 本身是挂载点时使用 `mountpoint` 这项保护。按数据量、网络和读取费用设置频率及每批上限，避免积压或反复扫描。一个行情卷同时只允许一个同步任务。

```cron
17 * * * * cd /srv/market-data-hub && /usr/bin/mountpoint -q /srv/mdh-cold && /usr/bin/docker compose run --rm -T --no-deps --pull never -v /srv/mdh-cold:/cold collector python3 -B cold_storage.py sync /cold --limit 128
```

## 可选：S3

使用现有 PyArrow 的 [S3FileSystem](https://arrow.apache.org/docs/python/generated/pyarrow.fs.S3FileSystem.html)，无需另装 SDK。准备**非公开、已开启版本控制、单写者专用**的桶前缀；开启服务端加密和适当的保留策略。给一次性任务授予前缀内读取、列举、写入及必要的分段上传权限，不需要删除对象、创建或删除桶。仅从受信环境注入临时凭据，或使用受管运行角色。不要将凭据放进 URL、仓库、命令行值或 Web 配置。

```sh
# 调用环境已注入短期凭据和区域；不要把密钥直接写进命令。
docker compose run --rm -T --no-deps --pull never \
  -e AWS_REGION -e AWS_ACCESS_KEY_ID -e AWS_SECRET_ACCESS_KEY -e AWS_SESSION_TOKEN \
  collector python3 -B cold_storage.py sync s3://my-private-bucket/market-hub --limit 16
```

自建兼容服务可额外传 `-e MDH_S3_ENDPOINT=https://s3.example.com:9000`，只接受 HTTPS 主机和可选端口，不接受路径、用户信息、查询参数或 `AWS_ENDPOINT_URL[_S3]`。`s3://桶名/前缀` 中每个前缀段使用字母、数字、短横线、下划线或非首位的点。首次用少量数据做一次写入、第二次复用、隔离提取，确认权限、区域、证书及兼容性。项目测试使用 PyArrow 文件系统模拟，不代表已验证你的真实桶。

**不要让多台机器或其他程序同时写同一前缀。** PyArrow 的输出流不支持条件创建。程序对同一行情卷加锁，写前查对象，只对不存在的键打开输出流；这不是跨主机锁。重复同步会重新下载命中的完整对象做 SHA-256 校验，可能产生请求和流量费用。需要可立即读取的存储类型；转入需解冻的归档层后，先由存储管理员解冻。

## 隔离提取一片

从巡检报告或以下只读查询取得实际登记的 `archive/date=…/market=…/kind=…/part-….parquet` 路径。确保该片在同步范围内且已经复制完成。

```sh
docker compose run --rm -T --no-deps --pull never collector python3 -B -c \
  'import sqlite3,storage; db=sqlite3.connect((storage.DATA/"market.sqlite3").as_uri()+"?mode=ro",uri=True); print(*db.execute("SELECT path FROM archive_parts ORDER BY path LIMIT 5"),sep="\n")'

docker compose run --rm -T --no-deps --pull never \
  -v /srv/mdh-cold:/cold:ro -v /srv/mdh-recovery:/restore \
  collector python3 -B cold_storage.py restore /cold \
  'archive/date=2026-09-01/market=futures/kind=aggTrade/part-00000000000000000001-00000000000000001000.parquet' /restore/new
```

把示例相对路径换成实际值；`/restore/new` 必须尚不存在且独立于行情目录和冷副本。使用 S3 时去掉 `/cold` 挂载，按上文传入只读凭据，并将 `restore` 后的 `/cold` 换为同步时的 `s3://桶名/前缀`。命令从可信清单定位内容，不要求原文件仍存在；写入隔离暂存目录，再校验字节、SHA-256、Parquet 字段、行数、序号和分区，成功后才发布到新目录，保留原归档相对路径。不会在线替换文件、切换数据库或修改索引。若分片已被合并并退出当前索引，需使用仍登记它的可信快照作为索引来源。

## 完整性与失败处理

同步只按 `archive_parts` 路径索引逐片读取，不遍历磁盘。读取在线分片时短暂持有合并共享锁，读出后先释放锁再解析 Parquet 和访问外部存储。单片压缩后上限 64 MiB，超过时停止，请另做完整快照并排查。对象键为 `sha256/<摘要前两位>/<完整摘要>.parquet`。每片对照清单检查原始文件，目标写入或复用后完整回读校验；成功才推进断点。合并后旧对象保留，不自动清理。

校验失败、锁冲突、权限或空间不足时命令非零退出；检查任务日志、磁盘和索引。已经存在但损坏的对象不会被直接替换。保留现场，可先对新的独立目录或私有前缀重新同步，再由管理员核对历史版本。摘要能发现意外损坏，不等于来源签名；只使用可信索引和存储端。
