# 在线更新的设计依据

核对日期：2026-12-19。部署步骤见 [README](../README.md#在线更新)。

## 查了什么

- 对照截图版本 Sub2API `v0.2.29` 的 [VersionBadge.vue](https://github.com/Wei-Shaw/sub2api/blob/v0.2.29/frontend/src/components/common/VersionBadge.vue) 相关模板和交互，通读 [system_handler.go](https://github.com/Wei-Shaw/sub2api/blob/v0.2.29/backend/internal/handler/admin/system_handler.go) 与 [update_service.go](https://github.com/Wei-Shaw/sub2api/blob/v0.2.29/backend/internal/service/update_service.go)。管理员查询 GitHub Release，服务端按平台下载，有校验文件时校验 SHA-256，备份并替换可执行文件，再单独重启。回退可用本地备份或最近最多三个较早的正式发布。菜单里的 Docker 手动回退提示则是固定镜像标签再执行 Compose。其 [Docker 说明](https://github.com/Wei-Shaw/sub2api/blob/v0.2.29/deploy/DOCKER.md)（全文）没有描述可直接复用的多服务编排更新器。
- 核对本仓库的 [Releases](https://api.github.com/repos/baoyuy/MarketDataHub/releases)（查询时为空）、[镜像工作流](https://github.com/baoyuy/MarketDataHub/blob/17248f728e91e864e199868676f16b97fa37a850/.github/workflows/container.yml)（全文）与 [成功构建](https://github.com/baoyuy/MarketDataHub/actions/runs/50464769895)（API 字段）。匿名查询成功构建时得到 `sha-17248f7`。不能把 `main` 的最新提交直接当作已发布镜像，也不能要求先有 Release。
- 核对 Docker 的 [Compose 文件合并](https://docs.docker.com/compose/how-tos/multiple-compose-files/merge/) 与 [compose up](https://docs.docker.com/reference/cli/docker/compose/up/) 相关段落，并在 Compose v5.7.0 实测。默认加载 `compose.override.yaml`；`up` 重建时保留挂载，`--no-build --pull never --wait` 使用已拉取的本地镜像并等待服务健康。

## 取舍和验证边界

采用现有 GitHub Actions、GHCR 和 Docker Compose，不增加运行时依赖。借鉴版本菜单、确认、回退白名单和任务独立于浏览器的做法，不移植上游的二进制替换逻辑：本项目有三个只读容器，更新必须跨越 Web 自身的生命周期。宿主机更新器只接受固定操作和提交号，不从请求读取命令、镜像仓库、URL 或文件路径。其信任边界是部署用户、官方仓库和 GHCR；校验提交号与固定摘要不等于独立的发行签名。

隔离测试使用两个本地镜像、三个临时服务和合成健康检查，覆盖更新、回退、故意失败后恢复原摘要，并核对挂载内的验证文件。GitHub 查询与这些测试分开验证。未在生产服务器执行升级，未验证未来版本的数据格式兼容性、所有 Docker 引擎版本或非 Linux 宿主机的套接字转发。

## Web 内置单管理员登录（2026-12-20）

- [登录页](../web/login.html)和[会话管理](../admin.py)随 Web 镜像分发。[Web 路由](../web.py)默认要求会话，包括直连容器端口；只公开健康检查、登录及其静态资源。Nginx 仅提供 HTTPS 反代。v1.0.0/v1.0.1 的独立登录、认证子请求和页面替换不能与新入口叠加，切换流程见[迁移说明](../README.md#从旧版迁移到内置登录)。
- 延用 [Python hashlib](https://docs.python.org/3.12/library/hashlib.html#key-derivation) 的 PBKDF2-HMAC-SHA256、16 字节随机盐、600000 次迭代和恒定时间比较，兼容原有私密哈希。持久化的是独立卷里的密码记录，不是会话。登录 Cookie 限当前主机、HttpOnly、SameSite=Lax；公网使用 Secure 和 `__Host-` 前缀，本机 HTTP 回环地址使用不同的 Cookie。写操作另验 Origin。Web 重建后用原密码重新登录。
- 浏览器只提交操作和目标提交号，Web 校验管理员会话、同源请求和匹配操作头后，从镜像读取实际版本，通过只读挂载中的 Unix 套接字发送请求。更新器每次启动生成新的临时 Web 凭据，主机私有凭据不进入容器。Web 无 Docker 权限，更新器独立核实官方成功构建、固定摘要、认证标记和实际挂载。拒绝不含内置登录的旧镜像，避免回退后公开看板。
- 更新任务独立于 Web 会话。连接中断后只轮询状态，不重复提交结果未知的 POST。浏览器测试使用临时账号与模拟升级任务；容器验证仅使用隔离卷和虚构账号，不操作生产数据或实际发布。
