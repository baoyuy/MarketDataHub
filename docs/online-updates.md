# 在线更新的设计依据

核对日期：2026-12-19。部署步骤见 [README](../README.md#在线更新)。

## 查了什么

- 对照截图版本 Sub2API `v0.2.29` 的 [VersionBadge.vue](https://github.com/Wei-Shaw/sub2api/blob/v0.2.29/frontend/src/components/common/VersionBadge.vue) 相关模板和交互，通读 [system_handler.go](https://github.com/Wei-Shaw/sub2api/blob/v0.2.29/backend/internal/handler/admin/system_handler.go) 与 [update_service.go](https://github.com/Wei-Shaw/sub2api/blob/v0.2.29/backend/internal/service/update_service.go)。管理员查询 GitHub Release，服务端按平台下载，有校验文件时校验 SHA-256，备份并替换可执行文件，再单独重启。回退可用本地备份或最近最多三个较早的正式发布。菜单里的 Docker 手动回退提示则是固定镜像标签再执行 Compose。其 [Docker 说明](https://github.com/Wei-Shaw/sub2api/blob/v0.2.29/deploy/DOCKER.md)（全文）没有描述可直接复用的多服务编排更新器。
- 核对本仓库的 [Releases](https://api.github.com/repos/baoyuy/MarketDataHub/releases)（查询时为空）、[镜像工作流](https://github.com/baoyuy/MarketDataHub/blob/17248f728e91e864e199868676f16b97fa37a850/.github/workflows/container.yml)（全文）与 [成功构建](https://github.com/baoyuy/MarketDataHub/actions/runs/50464769895)（API 字段）。匿名查询成功构建时得到 `sha-17248f7`。不能把 `main` 的最新提交直接当作已发布镜像，也不能要求先有 Release。
- 核对 Docker 的 [Compose 文件合并](https://docs.docker.com/compose/how-tos/multiple-compose-files/merge/) 与 [compose up](https://docs.docker.com/reference/cli/docker/compose/up/) 相关段落，并在 Compose v5.7.0 实测。默认加载 `compose.override.yaml`；`up` 重建时保留挂载，`--no-build --pull never --wait` 使用已拉取的本地镜像并等待服务健康。

## 取舍和验证边界

采用现有 GitHub Actions、GHCR 和 Docker Compose，不增加运行时依赖。借鉴版本菜单、确认、回退白名单和任务独立于浏览器的做法，不移植上游的二进制替换逻辑：本项目有三个只读容器，更新必须跨越 Web 自身的生命周期。宿主机更新器只接受固定操作和提交号，不从请求读取命令、镜像仓库、URL 或文件路径。其信任边界是部署用户、官方仓库和 GHCR；校验提交号与固定摘要不等于独立的发行签名。

隔离测试使用两个本地镜像、三个临时服务和合成健康检查，覆盖更新、回退、故意失败后恢复原摘要，并核对挂载内的验证文件。GitHub 查询与这些测试分开验证。未在生产服务器执行升级，未验证未来版本的数据格式兼容性、所有 Docker 引擎版本或非 Linux 宿主机的套接字转发。
