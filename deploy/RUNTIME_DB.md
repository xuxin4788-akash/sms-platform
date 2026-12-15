# PostgreSQL 应用账户切换

仅用于已完成口令轮换的标准生产 Compose 项目。先结束四小时同步，确认没有其他部署进程。在仓库根目录以 .env 所有者执行。已有自定义 Compose 覆盖文件的环境需要单独整合。

- 执行 `python3 deploy/runtime-db.py apply` 会备份数据库、构建应用、创建受限账户、生成独立随机密码、写入本机的 .env 和 docker-compose.override.yml，再重建 app 和刷新 Nginx。不会重建 db 或更改原管理员口令。请勿将 .env 或展开后的 Compose 配置发给他人。
- 执行 `python3 deploy/runtime-db.py check` 检查运行账户、数据库连接、权限和首页。重复 apply 只检查已启用的配置。
- 需要回退时执行 `python3 deploy/runtime-db.py rollback`。回退恢复原 sms_user 连接，禁用 sms_runtime 登录并清除其密码，不回滚业务数据。不要手动删除覆盖文件。
- 日常务必从项目根目录使用默认的 `docker compose`，保留 .env 和自动加载的覆盖文件。显式指定单独的 docker-compose.yml 会绕过账户隔离。运行旧的管理员口令轮换和数据库网络维护脚本前，先回退账户切换，维护完成后再 apply。

## 后续数据库结构变更

运行模式不再由 Web worker 执行迁移。含表结构变更的版本须单独安排维护窗口，暂停自动同步并备份。新增表或操作时先审核并更新 runtime-grants.sql 白名单。在已构建新镜像且确认迁移兼容的情况下，用一次性维护进程完成迁移。此处仅迁移命令显式使用基础配置。

```bash
set -e
docker compose build app
docker compose -f docker-compose.yml run --rm --no-deps -T -e SMS_DB_MODE=migrate app python -c 'import app'
docker compose exec -T db psql -X -v ON_ERROR_STOP=1 -U sms_user -d sms_platform < deploy/runtime-grants.sql
docker compose up -d --no-deps --force-recreate app
python3 deploy/runtime-db.py check
docker compose exec -T nginx nginx -s reload
```

sms_runtime 有业务读写权限，能读取应用所需的敏感配置。角色分离并不隔离不同员工的数据，仍依赖平台接口授权。旧话机记录仅授予查询权限，短信恢复台账未列入授权清单。恢复及审计脚本如需读取受限表，应由维护人员在单独维护环境执行。

## 发布后只读验收

在服务器仓库根目录运行 `bash deploy/verify-release.sh <已发布的完整提交号>`。脚本要求当前版本包含指定提交，核对 Git、工作区、应用容器及 Nginx 实际提供的静态文件，检查数据库端口、运行身份和登录页。仅在 Nginx 容器内通过回环地址测试 HTTPS，未验证公网证书。命令不拉取代码、不重启服务、不切换角色。输出“待完成”表示需要另行安排运行账户切换。自动更新期间如遇版本变化，等本轮同步结束再执行。

## 手动完成部署和定时备份

四小时更新窗口结束后，在已快进至审核提交的标准生产目录运行 `bash deploy/finish-rollout.sh <完整提交号>`。脚本先生成备份并实际恢复到无网络的临时 PostgreSQL，再构建并用断网临时容器运行独立 SQLite 业务测试。已有 runtime 覆盖文件时重建应用并验证，否则调用上述切换流程。已有受限账户会重新应用授权白名单，包含可选的历史话机价格表只读授权。运行过程中应用会短暂重启。生产验收只读核对实际数据库中的授权归属和分机绑定，不创建测试账号，不调用供应商。

仅标准路径 /opt/sms-platform 会安装 sms-verified-backup.timer。每天 UTC 06:30（委内瑞拉 02:30）备份，停机错过的任务会在下次启动时补跑。检查 `systemctl list-timers sms-verified-backup.timer` 和 `journalctl -u sms-verified-backup.service`。用 `systemctl disable --now sms-verified-backup.timer` 停用后续定时任务。不会启动 GitHub 自动更新。

本机备份位于 /opt/sms-platform-backup/daily，含业务敏感信息，限制目录及文件权限。仅恢复演练成功的备份生成 .sha256 文件。任务不自动删除旧文件；按容量安排保留策略和异地加密副本。备份盘可用空间不足数据库大小四倍加 1 GiB 时提前退出。若 Docker 使用独立磁盘，还需单独留出恢复空间。备份只覆盖应用数据库，不含 PostgreSQL 角色、环境文件、证书或外部附件。

## Infinity 归档

在已验收的暂停、零单价、无待发邮件的 33b499d 运行环境，手动运行
`bash deploy/rollout-infinity.sh "$(git rev-parse HEAD)"`。首次部署复用邮件保护脚本并安装独立定时器。
如果部署成功但运营商拉取失败，查看 `journalctl -u sms-infinity.service -n 30 --no-pager`。
仅重试同步用 `systemctl start sms-infinity.service`，停止定时拉取用
`systemctl disable --now sms-infinity.timer`，不删除数据。定时任务不执行 git 或部署操作。
原始话单包含个人信息，按生产数据库权限管理，仅向管理员显示必要字段。未配置自动清理。
