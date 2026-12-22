# 1B-2 招聘附件上线清单

本清单用于低峰发布前复核。开发验收使用隔离数据库、内存存储和模拟客户端，未连接生产桶。

## 配置与最小权限

在同地域主机使用以下配置模板。凭据由运维通过安全渠道注入，禁止提交到仓库或粘贴到日志。

```dotenv
STAFF_OSS_ENDPOINT=oss-na-south-1-internal.aliyuncs.com
STAFF_OSS_REGION=na-south-1
STAFF_OSS_BUCKET=
STAFF_OSS_ACCESS_KEY_ID=
STAFF_OSS_ACCESS_KEY_SECRET=
```

- 使用墨西哥独立私有桶，开启阻止公共访问，限定 HTTPS。专用 RAM 身份仅授权该桶 staff/v1/* 下的 oss:PutObject、oss:GetObject、oss:DeleteObject。检查版本控制、保留策略、备份和复制是否会阻止到期删除或留下历史副本。禁止对所有对象统一设置 60 天生命周期，录用人员的附件不在清理范围内。
- 使用既有 STAFF_DOCUMENT_KEY，独立加密备份并验证恢复。不要重新生成、输出或上传密钥。保持 .env 为权限 600 的普通文件，保留本地 SES 补丁、反馈主题和邮件暂停配置。
- 未配置桶或凭据时，新上传及需要访问 OSS 的预览返回 503，独立 worker 跳过清理。旧数据库证件仍可读取。
- 在获准的隔离环境用虚构资料实测同地域内网 DNS、TLS、虚拟主机签名、加密上传、授权预览、删除与重复删除、匿名读取被拒。确认应用、代理、日志采集和错误追踪不记录邀请链接、请求体及身份信息。禁止使用真实候选人资料做探针。

## 切换前

1. 核实 staff 模块版本、角色冲突和 v2 契约。若仍为 v1，单独审批迁移与停写窗口，先验证备份恢复。在隔离副本使用维护账户演练 deploy/install-staff.sql，核对历史档案、唯一索引和 sms_runtime 最小权限。运行时不得执行 DDL。
2. 核对 Git 目标、配置摘要、运行镜像、原权限与计费摘要、邮件暂停及待发数、备份、员工会话、心跳和短信队列。保留回退镜像和配置。旧 deploy/release-staff.sh 有早期版本与文件范围限制，不适用于本次合并发布。
3. 在隔离环境运行 bash deploy/test-mail-image.sh <候选镜像> --staff、PG16 迁移与恢复测试、浏览器及 JavaScript 回归。验证公开链接不需登录，三项必传，非授权角色访问证件返回 403，审计与到期清理正常。

## 切换与验收

- 经批准后按低峰维护流程切换，保证 app、sms-platform-worker、sms-work-watch 镜像一致，SMS_DB_MODE=runtime，ENABLE_IN_PROCESS_WORKERS=0，sms-worker.service 独占 background.lock。确认 Web 和独立 worker 获取一致的 OSS 配置，禁止输出值。
- 确认静态目录可读，重新渲染 Nginx 模板并检查生效配置。单独 reload 不会执行镜像入口的模板渲染。验证 /api/staff/apply/ 上限 12m、代理覆盖 X-Real-IP、邀请入口关闭访问日志、填报页 no-referrer，禁止绕过代理直连应用。
- 运行 bash deploy/verify-release.sh <完整提交号> 和 bash deploy/check-db-modules.sh。核对 HTTPS 静态文件、独占锁、服务稳定性、邮件暂停、授权与计费摘要。生产只读验收不提交申请、不打开证件。两者都会产生业务记录。
- 清理任务按委内瑞拉日运行，重启可重扫，按每批 25 条删除已淘汰满 60 天的对象。核对 staff_review_log 的 attachment_cleanup、失败告警和滞留对象。对上传补偿失败按版本号核对元数据后人工复核，禁止批量清桶。
- 异常时停止新申请和清理，保留审计与对象，恢复匹配 v2 契约且支持附件的已验证镜像及配置。若首次升级仅有 v1 回退点，须在开放写入前完成验证，失败按停写备份方案恢复匹配的数据库和镜像。开放写入后禁止覆盖新增档案或直接启动 v1。

## 阶段 0 的离线浏览器镜像

生产机不安装软件。首次需要在可信、可联网、与生产同架构的 Linux 构建机准备依赖。
构建上下文仅包含 Dockerfile 和 requirements.txt。使用已核对的运维脚本提交作为 OPS。
在构建机的项目目录执行以下命令，记录输出的镜像 ID。

```bash
set -euo pipefail
git archive "$OPS" requirements.txt deploy/staff-browser.Dockerfile |
  docker build -t sms-local:staff-browser-deps -f deploy/staff-browser.Dockerfile -
docker image inspect -f '{{.Id}}' sms-local:staff-browser-deps
docker save sms-local:staff-browser-deps | gzip -1 | ssh "$PROD" 'docker load'
```

也可经受控离线介质传输镜像并执行 docker load。生产机将 EXPECTED 设为上一步记录的完整镜像 ID，
在本地按 ID 核对后断网构建一次性测试镜像。测试运行时由阶段 0 脚本只读挂载目标源码，不注入生产环境变量。

```bash
( set -euo pipefail
test "$(docker image inspect -f '{{.Id}}' sms-local:staff-browser-deps)" = "${EXPECTED:?}"
printf '%s\n' 'FROM sms-local:staff-browser-deps' 'RUN chromium --version && python -c "import playwright.sync_api"' |
  docker build --network none --pull=false -t sms-local:staff-browser-qa - )
```

镜像存在不代表测试通过。阶段 0 必须通过 13 项浏览器测试且无跳过。OSS 使用 boto3 s3 签名和虚拟主机寻址。
新探针通过后才核查上次固定的虚构对象，只有授权 GET 成功时才删除旧对象，必须确认 404 NoSuchKey。
403 无法证明对象是否存在。不得以修改桶公开权限、关闭匿名检查或忽略清理失败作为放行手段。

## 2026-12-21 单机预检及切换

生产应用固定 b23f1b0。运维提交只通过 git show 导出，不把 main 最新提交直接合入生产。
没有第二台构建机时，先 git fetch origin main，使用如下两文件上下文。此步骤需要访问 Docker Hub、Debian 和 PyPI，
不传入生产配置、构建参数或凭据，不在宿主安装 Python 包。代理站点只允许临时挂载经审核的公开 CA 链，禁止关闭 TLS 校验。

```bash
( set -euo pipefail; cd /opt/sms-platform; umask 077
d=$(mktemp -d); trap 'rm -rf -- "$d"' EXIT
git archive 7bd63dc7225deefdf66713742b07c2a0d940ac1c requirements.txt deploy/staff-browser.Dockerfile | tar -xC "$d"
DOCKER_BUILDKIT=1 docker build -t sms-local:staff-browser-qa -f "$d/deploy/staff-browser.Dockerfile" "$d" )
```

浏览器用例通过独立临时源码树运行，断网执行，不修改发布镜像。阶段 0 通过后保留证据目录和候选镜像。
默认维护窗口为委内瑞拉时间 00:00–07:00 和 13:00–14:00，对应北京时间当天 12:00–19:00 和次日 01:00–02:00。结束时刻不计入窗口。每日 14:30 自动备份执行期间由 backup.lock 与服务空闲检查自动避让。

使用 release-cases-a59c15f.py 时，启动门禁要求当前窗口剩余时间超过 25 分钟，午休发布须在委内瑞拉时间 13:35 前通过启动门禁。停服前、停写后和开放前继续复核余量，不能跨窗口延续。
脚本由值班人员手动启动。建议在 tmux 中执行，避免控制台断开。不会生成定时器。

停写前运行全量备份及隔离验证。停写后使用 PG16 CREATE DATABASE ... TEMPLATE 保留禁连 v1 副本，
独立校验数据库级权限，逐字节比对迁移前后摘要。旧数据目录、阶段 0 证据及本次备份都按敏感数据保护。
要求 Compose 支持 !reset，公网关闭时先重建不映射端口的 Nginx 检查新配置和 HTTPS 静态文件。
正式启动 worker 前写入 writes-open。此前失败，自动恢复停写点 v1、配置和原镜像；
此后任何后台任务都可能已经写入或发送通知，只允许用 v2 恢复服务并人工排查，禁止覆盖新数据。
中断计时从请求停止 Nginx 到重新发布 443 并通过容器内 HTTPS 登录页检查，不包含外网客户端链路。
成功后禁连副本仍占用空间，审核确认及备份留存期满足前不要删除。切换完成后无需浏览器镜像时，
确认没有容器使用再执行 docker image rm sms-local:staff-browser-qa。禁止全局清理镜像。
