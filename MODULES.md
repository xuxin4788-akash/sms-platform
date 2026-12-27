# Pagoserve 模块与发布检查

应用沿用 Flask、PostgreSQL、Nginx 和现有监控进程。代码按职责拆分，共享同一套部署环境。模块之间仍可能通过数据库、配置和请求互相影响。

## 当前边界

| 功能 | 维护入口 | 变更时联测 |
|---|---|---|
| 启动与装配 | app.py | Flask 配置、请求钩子、连接生命周期、依赖注册、兼容导出、CLI 和后台任务入口 |
| 登录与会话 | auth/api.py、routes.py、scope.py | 登录、单会话、强制下线、个人额度、角色和团队范围。/login 与 /panel 共用 panel |
| 系统设置与 AI | settings/api.py、routes.py、limits.py、prices.py | 账单设置、每日额度、团队通道、日志、AI 状态与流式响应 |
| 数据库启动模式 | database/runtime.py、legacy_schema.py | runtime 只读校验运行账户和契约。legacy 和 migrate 调用 init_db，保留测试接口 |
| 联系人与国家助手 | contacts/normalization.py | 号码、默认前缀、模板变量与联系人范围 |
| 报表缓存与取价 | reports/cache.py、pricing.py | 缓存键、有效期、分段、历史价格和未归属记录。单价通过回调取值 |
| 时间、HTTP 参数、错误处理 | core/time_utils.py、http_utils.py、errors.py | UTC 存储、委内瑞拉日期边界、分页、单价和错误响应 |
| 维护命令和后台任务 | cli.py、worker.py | 旧命令入口、信号退出、单实例、缓存清理 |
| 数据库和认证 | database/、auth/ | 连接回收、锁顺序、最小权限和密码校验 |
| 通道统计、管理员报表与团队结算 | reports/api.py、reports/routes.py | 原 endpoint、缓存命名空间、长查询超时、团队权限与金额 |
| 离线只读审计 | scripts/report_sources.py | 通过 shared_nodes 和 report_nodes 读取模块内的白名单定义，禁止启动应用和后台任务 |
| 团队统计 | reports/team_summary.py | 查询次数、团队归属、金额和导出 |
| 用户、团队、员工类别 | users/api.py、routes.py | 团队范围、分机库存、归档后同名重建 |
| 批量建号、改密、删除和 Excel | users/batch.py | 预哈希、加锁后复验、签名、凭据交付失败时回滚、禁止缓存 |
| 角色、菜单和用户权限 | users/permissions.py | 个人覆盖、组长与 Data Agent 隔离、管理权限 |
| 联系人、分组、导入和卡片 | contacts/api.py、routes.py | APP 和分组可见性、归属校验、跨团队访问 |
| 联系人保留与定时清理 | contacts/cleanup.py | 事务锁、委内瑞拉日期、清理与成功标记原子提交 |
| 授权写入、审计与撤权 | account_grants.py | 组长、Data Agent、档案解绑、监控接收人 |
| 报表范围与导出授权 | access_policy.py | 报表、Excel、跨团队隔离 |
| 业务配置、国家线路 | business_policy.py | 路由、分机、额度与结算 |
| 员工档案 | staff/api.py、routes.py、directory.py、bindings.py、schema.py | 同一账户唯一、每人两户、并发、审批和撤权 |
| 入职与招聘风控 | staff/onboarding.py、application.py、workflow.py、risk.py | 招聘归属、角色隔离、审批版本、原子发号、复聘与黑名单 |
| 证件 | staff/documents.py、photos.py | 仅系统管理员、密钥缺失、无效文件、脱敏和审计 |
| 面板基础层 | core/assets.py、templates/index.html、static/js/core/ | 资源版本、登录失效、签到、双语和委内瑞拉时间 |
| 导航与首屏 | static/js/app.js | 登录、签到、导航、仪表盘、页面加载与统一弹窗。初始化不加载业务页 |
| 报表页面 | static/js/pages/reports.js | 用量、账户、团队、结算、工作质量、图表、导出与个人浮窗设置 |
| 报表文件下载 | static/js/core/download.js | 网页触发浏览器下载，安卓等待 MobileNative.saveFile 返回，由原生桥接层提示保存位置或分享方式。调用方保留截断提示并处理失败。 |
| 配置页面 | static/js/pages/config.js | 团队 API、角色菜单、统一配置、留存、清理和 AI 助手 |
| 用户管理页面 | static/js/pages/users.js | 按路由加载、角色搜索、批量建号、改密、导出、分机和 StaffUI |
| 联系人和分组页面 | static/js/pages/contacts.js、groups.js | 首次加载、快速切换、联系人卡片、分组编辑和导入导出 |
| 员工档案页面 | static/js/staff.js、static/js/staff/ | 点击加载、管理端与组长端、证件按需读取 |
| 短信发送与回执 | sms/dispatch.py、dr.py，复用 sms_numbers.py、sms_audit.py、sms_billing.py | 两阶段提交、额度锁、价格快照、失败审计、待处理恢复、回执与保留期任务 |
| 模板、通道配置与短链 | sms/routes.py、shortlinks.py | 保留凭据更新策略与短链事务归属，邮件复用短链助手 |
| 短信记录与活动 | sms/records.py | 页面和 CSV 共用筛选，流式导出使用独立只读可重复读事务、UTC 与 60 秒超时 |
| 短信与记录页面 | static/js/pages/sms.js、records.js | 普通发送、快捷浮窗、Android 嵌入页共用同一模块实例和提交锁。记录、内容搜索和动态流共用记录模块 |
| 邮件路由与配置 | mailer/api.py、routes.py、config.py | 31 条路由及回调豁免、价格、凭据双读与 APP 发件人范围。邮件统计仍由 reports 注册 |
| 邮件队列与反馈 | mailer/queue.py、feedback.py、mail_guard.py、ses_feedback.py | 队列锁、暂停、频率、授权、退订、回执与回信归属。保留本地 SES 补丁接口 |
| 邮件页面 | static/js/pages/email.js | 按路由加载发送、记录、回信、发件人、价格及统一配置页邮件区块。暂停时禁止发送 |
| 语音配置、外呼及报表 | voice/api.py、routes.py、infinity.py | Infinity 令牌加密、分页、缓存上限、录音与挂断。运营商 +8 转 UTC 存储，VE 展示 |
| 话单回调 | voice/callbacks.py | 两个回调 endpoint、通话匹配、终态幂等及缓存失效 |
| 分机 | voice/extensions.py | 密钥、库存、补分配、分机归属快照与跨源保护 |
| 语音及分机页面 | static/js/pages/voice.js、extensions.js、voice-filters.js | 按路由加载，复用报表筛选，已转换的 VE 时间直接展示 |
| 电话与报表同步 | infinity_archive.py、report_refresh.py | 话单时间、分机归属、重复统计 |
| 签到与心跳 | work_watch.py、watch/core.py、watch/api.py、watch/routes.py | 业务事务保存点、门禁和心跳 |
| 扫描和提醒 | watch/scanner.py、watch/events.py、scripts/idle_intervals.py | 在线状态、警告统计、管辖范围 |

## 依赖和维护入口

app.py 负责组装服务并保留公共助手的旧名称。向子模块显式传入所需回调，禁止传递整个应用模块。core、reports、database、auth、settings、watch、users、contacts、sms、voice 和 mailer 可单独导入，导入时不得加载 app、连接数据库或启动线程。

认证、设置、短信、语音、邮件、用户和联系人模块通过各自的 `api.install(app, deps)` 直接注册 Flask 路由，保留原函数名作为 endpoint。变更时核对登录检查、Data Agent 白名单和报表超时条件。app.py 注入团队范围及分机服务。短信模块注册 24 条规则，短信统计汇总仍由 reports 注册。语音模块直接注册 26 个 endpoint、27 条规则，包括补分配。通话统计汇总 voice_statistics 仍由 reports 注册。批量改密先计算哈希，持锁后再次校验会话、权限和确认签名。清理循环由现有任务入口启动，跨进程防重依赖数据库中的成功日期。

只读审计通过 `scripts/audit_overview_scope.py` 的 `definitions` 读取模块定义。改动权限或联系人助手时联测 `audit_contact_scope.py`，避免只读脚本意外执行应用初始化。

维护命令可用 `python cli.py <命令>` 或原有的 `python app.py <命令>`。两个入口共用应用初始化和命令分发，执行命令时强制关闭 Web 内嵌后台任务。独立后台任务由 worker.py 运行。

- `audit-routes`、`audit-infinity [YYYY-MM-DD]`、`watch-work`、`scan-work` 要求 SMS_DB_MODE=runtime。运行账户不做 DDL。
- `sync-infinity` 和 `sync-ses` 会同步外部服务，离线测试仅用模拟依赖。
- `import-mail-permissions` 从标准输入逐行读取 JSON，使用维护账户，跳过表结构初始化。

## 壳与页面的约定

- 认证和设置合计 16 个 endpoint、17 条规则。登录页及 API 缓存头由 app.py 统一处理，模块直接注册原 endpoint，保留请求鉴权、超时、导出与回调判断。
- 各 install 返回的 SimpleNamespace 只列出明确公开的名称。入口通过 _publish 导出新模块的服务，通过 _publish_names 限定旧模块的兼容名称。跨模块可替换函数通过延迟回调解析。
- 角色菜单原始文案在首屏翻译前由壳保存。切换页面时通过 pageAction 调用 createPage 返回的方法。通话和无行为时长共用 core/format.js 中的 voiceCdrClock，报表无需预先打开语音页。
- 仅在隔离环境执行测试。回退本批只需撤销代码提交，前后端资产保持同一版本，无数据库迁移。

## 新功能如何接入

- 每项独立业务建立自己的目录、接口、数据访问、页面及测试。应用入口负责注册和传入依赖。业务模块避免反向导入 app 或启动后台进程。
- 权限校验保留在后端。账户授权与员工解绑共用同一事务，失败一并回滚。其他业务模块通过员工模块公开函数访问绑定，证件只走独立管理员接口。
- 面板脚本与样式按路径和内容生成统一版本，首次计算后在进程内缓存。发布时应用和 Nginx 使用同一构建并重启应用进程。模板通过 import map 统一嵌套依赖版本，要求浏览器支持 ES 模块和 import map。不要手写版本参数。
- 新页面从 core/ 显式导入 API、状态、格式和语言助手。bridge.js 为旧脚本提供全局兼容。报表、配置、短信、记录、语音、分机、邮件、用户管理、联系人和分组按需动态导入，createPage(ui) 接收界面回调，复用已加载页面并避免迟到的响应覆盖新页面。
- 报表以 DATA_SPEC.md 和现有回归基准为依据。后续甲方分案回款导入和绩效计算各自独立，按业务时间查询绑定历史，无需读取证件。
- 数据库新增结构提供可重复执行的安装脚本和最小权限。部署前核对运行环境差异及自定义补丁。验收检查代码、镜像及静态资源。模块拆分本身不要求增加容器。

## 本地测试

只在隔离环境中配置 TEST_POSTGRES_URL，指向专用临时 PostgreSQL，禁止连接生产库。浏览器测试需要 Playwright 和系统 Chromium。

```bash
export APP_ENVIRONMENT=test
export PYTHONPATH=.:tests
python tests/test_module_boundaries.py
python -m unittest discover -s tests -p 'test_*policy.py'
python -m unittest test_cli_policy test_timezone_audit
python -m unittest test_user_archive test_user_filters test_contact_scope_audit
python -m unittest test_group_lead_browser test_work_watch_browser test_work_watch test_user_archive
node --test tests/test_*.js
```

GitHub 工作流 voice-tests.yml 检查依赖、业务策略、JavaScript 及话务回归。浏览器测试目前在本地运行。正式发布仍需单独验收，源码测试无法证明生产配置正确。

## 后续拆分顺序

1. 员工综合报表提取一套查询、排序和导出逻辑，核对相同范围的账号集合和金额。

## 入职 staff v8 后端接口

- staff/capture.py 管理 `/api/staff-portal/payout-capture/token`、本人状态及照片。`/capture/<token>` 是独立扫码页，`POST /api/staff/capture/<token>` 限流且只能上传一次。static/js/staff/capture.js 负责直拍、重拍与预览，本地 qrcode-generator 2.0.4（MIT）按需加载。Nginx 和 Gunicorn 访问日志排除拍照链接。
- VE 收款变更经 staff/portal.py 进入修改队列。管理员使用 `GET /api/staff/change-requests/<rid>/photo` 与原 portrait 并排核对，批准时复查旧值与权限后才写入。BO 不要求收款核验照。

- 上线前由所有者显式安装 staff v8，随后核验 cases v2、payroll v3。Web 不执行迁移。staff/handover.py 只读计算 09:30 缺卡提醒，worker.py 不执行解绑。watch/activity.py 提供共用的签到记录和停止工作逻辑。
- 工作账号绑定页沿用 GET /api/staff 返回的 VE 分界、打卡时间和权限。POST /api/staff/bindings/batch-unbind 接受 team、action（request、release、approve）和 1–200 个 items，每项含 profile、account、binding，批准需带 pending。staff/shift_api.py 按用户 ID 升序加锁并复核整批归属、绑定及申请，按服务端时间决定组长是否需要审批。生效时 rotated_passwords 仅随 private, no-store 响应交付，关闭回执清空。
- GET /api/staff/bindings/no-checkin-alerts 只向具备花名册权限的管理员返回授权团队当日缺卡账号。GET /api/staff 返回当前团队 no_checkin_alerts。侧栏与数据面板共用提醒，绑定页复用批量接口（另支持 /api/staff/bindings/unbind），confirm_absence 逐项携带 late_checkin_ve，锁内复核后生效。
- GET /api/staff/handover-log 及 /export 支持 team、date_from、date_to、lead_id、event_type、q，日期按 America/Caracas，默认当天。组长只见本组，纯文本 XLSX 导出需团队 export，组长另受账户 read_export 限制。

- `staff/onboarding.py` 在原有可见范围内为候选人、邀请链接和招聘漏斗返回 `recruiter_id`、`recruiter_name`。候选人同时返回 `invite_label`，兼容原 `referral_label`。邀请链接列表支持 `GET /api/staff/invite-links`，沿用 `/links` 的权限与返回值。工作台按招聘人 ID 筛选，候选人列表也接受 `recruiter_id` 查询参数。
- `staff/portal.py` 的管理端花名册列表和详情显示招聘人，列表提供本队 `recruiters` 选项。列表与 XLSX 导出共用 `recruiter_id` 筛选。员工自助资料与工资接口不包含招聘人信息。

- `staff/importer.py` 处理 GET `/api/staff/roster/import-template` 和 POST `/api/staff/roster/import` 的实时字典、发号和批量入职。与阶段表共用 `core/spreadsheet.py` 和 `static/js/core/spreadsheet.js` 读写及展示行级错误。
- staff/routes.py 的 POST `/api/staff/profiles` 与 `/api/staff` 的 create 共用手工建档、证件加密与审计。staff/portal.py 在 me 返回 missing_fields，POST `/api/staff-portal/complete-profile` 仅允许改密后在访问期内的本人补缺。staff/attachments.py 复用私有 OSS 加密上传与失败清理。员工主页按缺项展示，BO 不要求收款账号。
- staff/accounts.py 与 auth/routes.py 处理个人账号、首登改密及离职宽限期。staff/portal.py 管理 /api/staff-portal/me、password、payout、change-requests、change-requests/<rid>/cancel，以及 /api/staff 下的 roster、roster/export、roster/<pid>、portal、reset-password、resign、revoke-access、lead-roster、change-requests 及审批。static/js/staff/roster.js 注册三个独立角色视图，activity.js 生成授权范围内的报表预筛链接。


- `auth/routes.py` 的 POST /api/auth/password 仅供人事本人验证旧密码后轮换密码和会话。批量重置由 users/batch.py 在预览和锁后按团队与角色复核。
- `/api/access/<uid>` 为培训员分配完整成员授权，与正式组长共用互斥和 account_grants 撤权清理。auth、voice、watch 与 access_policy 按当前团队授权限定监控、录音、收件箱和改密。培训员仍使用 trainer 身份，不能代行团队管理员入职决策。
- `GET/POST /api/staff` 由 staff/directory.py 与 staff/routes.py 约束培训绑号，只允许 in_training 学员和本人获授权的账户，直接解绑无需审批。staff/workflow.py 在结业、淘汰时关闭培训绑定；staff/attribution.py 仅向 cases 提供正式归属，排除转正前绑定。


公开页为 /apply/<token>，后台入口为 #/staff-onboarding。所有路径相对于 `/api/staff`。除免登录申请外，沿用同源会话和现有写入保护。时间字段以 UTC 存储，展示时按 America/Caracas 转换。

| 路径 | 操作及边界 |
|---|---|
| `/links` | GET 查看归属链接。POST 创建时 source 必填。Computrabajo、Facebook 的 label 必须为空或省略，Recomendado 的 label 为组长名字（去首尾空白后 1–100 字符）。ttl_minutes 默认 1440，允许 1–2880，max_uses 默认 1。管理员代建时指定 recruiter_id。返回一次性可见的 token，作废时 POST 传 revoke 对应链接 ID。 |
| `/apply/<token>` | GET 仅验证是否可用。POST 使用 multipart/form-data，留空 website。业务字段可平铺（power_backup 同名多值）或放在 application JSON 字符串中，另附 resume 和 front、portrait 各自的 capture_id 与 viewer_token。拒绝响应隐藏命中原因。 |
| `/candidates`、`/candidates/<id>` | GET 限定列表和详情。管理员、人事及培训员在各自可见的详情中可查看同手机号或证件指纹的其他申请摘要，包含在途申请和淘汰原因，不返回关联档案的个人资料。培训可用 history=1 查看本人操作。POST 代录统一返回 403。公开申请命中名单仍返回正常的 201。 |
| `/candidates/<id>/review` | POST 包含 action、revision。退回或淘汰填写 reason，培训达标自动交本队，团队管理员提交 lead_approve 与 lead_id 直接入职。冲突后重查待办，禁止自动重放。 |
| `/targets` | GET 返回活跃团队，带 team_id 时返回该队活跃组长。 |
| `/lead-codes` | 管理员 GET 查询，POST 提交 lead_id、country、code 和 next_seq。 |
| `/blacklist` | 管理员 GET 查询，POST 提交 reason 与 profile_id 或 phone、identity。解封提交 lift 对应记录 ID 及 lift_reason。 |
| `/recruiter-summary` | GET 可选 date_from、date_to（YYYY-MM-DD），依照 DATA_SPEC.md 按申请日汇总参训、转正与淘汰情况。 |

### Postulación Gestión de Cobranza Remoto

- 公开申请要求 `first_names`、`last_names`、`email`、`age`（整数 18–80）、`contact_phone`、`identity`、`residence_state`。手机号兼容旧键 `phone`，不得同时提交两种键名。按链接的 country 选择 staff/application.py 的 STATES 或 PROVINCES。服务端生成 full_name 和 UTC created_at。
- `avail_9_to_6`、`has_stable_internet`、`has_android`、`has_computer` 必须分别提交整数 0 或 1。审核列表和详情的 `qualification_flags` 返回回答 0 的键名。旧档案空值不触发告警。
- `power_backup` 提交不重复的 JSON 数组，允许 Mini UPS、Powerbank、Estación de Energía、Planta Eléctrica、Ninguno。Otro 填入 `power_backup_other`，仅选 Otro 时数组传 []。Ninguno 必须单选且其他说明为空。
- staff.risk 统一校验 VE 手机并存为 +58 加十位号码，查询同时兼容本地十位和前导 0 的指纹。BO 保持原规则。身份证号在申请、补齐、手工建档、证件维护和导入时统一清理空白、点号、逗号与连字符。老员工导入按组长名忽略大小写匹配，空代号按国家补齐，数字或省略横线的工号先规范为代号加横线和至少三位序号，再检查重复。Binance ID 去除空白并保留前导零。
- 公开申请、老员工导入和首登补齐命中有效名单时记录 blacklist_hit。仅系统管理员和授权团队管理员在各自可见的花名册、审批列表和详情获得 blacklist_alert，包含 fields 和最新脱敏 reason，未命中为 null。导入结果 blacklist_alerts 附行号和档案 ID。申请人和员工个人端不返回警报。审批通过与新绑号仍要核查并解除限制。
- 手机与证件号分别计算 HMAC。提交失败不消耗邀请次数，仍计入防滥用限流。证件号使用独立证件密钥 AES-GCM 加密，绑定档案 ID 和 identity 字段。申请接口不回传原文、密文或指纹。
- 安装脚本兼容 v1 和早期 v2。运行账户只检查契约，缺字段须由维护账户执行迁移。

### 1B-2 私有附件与审核工作台

staff/attachments.py 负责提交补偿、授权与审计，staff/storage.py 负责 AES-GCM 与 OSS，staff/retention.py 仅由独立 worker 调度。GET /api/staff/<pid>/attachments/<field> 按需获取文件，identity 单独返回小型 JSON。原管理员 documents 的图片 view 同样返回二进制。static/js/staff/ 内 application、workbench、preview 分别管理表单、审批与临时 Blob URL。参见 [上线清单](deploy/STAFF-OSS.md)。

公开西语页面展示完整岗位和设备须知，无需 Google 登录。报名页通过 /api/staff/apply/<token>/capture-token 分别取得 front 和 portrait 的实拍凭据。手机 /capture/apply/<token> 仅可单次上传。提交时只附简历文件和两组凭据。员工门户按用途取得本人凭据，实拍对象由待审申请直接引用。back 仅兼容旧档案。使用证件密钥加密后存墨西哥 OSS 私有桶，淘汰满 60 天清理对象。

分栏预览须由后端鉴权、记入 staff_document_log 并以 no-store, private 流式返回。管理员可核验全部。本人名下人事、培训队列内培训员、相应团队管理员可看 portrait 和 resume。员工门户仅可查看本人 portrait，正式组长无附件权限。front 与 identity 除管理员外只对本人名下 hr_review 人事、training_review 培训员开放，其他请求返回 403。

迁移前检查是否有同名自定义角色，确认可信反向代理和日志保护已经就绪。v2 代码会拒绝 v3 数据库契约。正式发布前要安排停写窗口与可恢复的 v2 备份，切勿在迁移后直接启动旧镜像或删除版本标记。密钥轮换须同时考虑已有证件和不可逆匹配指纹。

## 案件导入、账户阶段与业绩试算

- `cases/routes.py` 统一检查团队和 case_import、manage 授权。前端 `#/case-imports` 对应 `static/js/pages/cases.js`，规则编辑器使用 `static/js/pages/intervals.js`。账户阶段配置、历史及文件操作并入 `#/users`，旧链接按权限重定向。`users/stages.py` 在用户事务内复用 cases 阶段逻辑，不增加用户路由。
- `cases/clients.py` 实现 GET `/api/cases/clients/import-template` 与 POST `/api/cases/clients/import` 的甲方及阶段增量导入。
- GET `/api/cases/account-stages/export` 和 POST `/api/cases/account-stages/import` 由 `cases/stages.py` 实现。文件覆盖和手动分配共用同一时间线切换逻辑。
- `cases/stages.py` 管理 GET/POST `/api/cases/stages`、PUT `/api/cases/stages/<sid>`、GET `/api/cases/account-stages`、GET `/api/cases/account-stages/<account_id>/history` 与 POST `/api/cases/account-stages/assign`。在职员工与组长通过 `staff/attribution.py` 查询。
- `cases/analytics.py` 提供 GET `/api/cases/performance` 和 `/api/cases/performance/export`，按 VE 业务日匹配账户阶段或采用案件账龄。复用 `cases/rules.py` 的奖金试算。区间规则按国家和阶段匹配固定档位，VE 按 USDT、BO 按 BOB 分开汇总，混合国家组长需先筛国家，口径见 DATA_SPEC.md。保留 priority_scoring 规则存储与校验，不提供打分或排序页面。
- cases v2 由 `deploy/install-cases.sql` 显式安装，依赖 staff v5。表为 case_clients、case_rule_versions、case_import_batches、case_assignments、case_repayments、case_import_issues、case_stages、case_account_stages。后两张表记录按团队、甲方隔离的阶段字典与账户分配历史。v1 数据升级保留空 client_id，需先在隔离库演练迁移，旧 v1 代码不接受 v2 契约。运行角色仅有 SELECT、INSERT、UPDATE，契约由 `cases/schema.py` 复用。

## payroll v3 · 工资与奖金逐日明细账

- `deploy/install-payroll.sql` 由数据库所有者安装，依赖 staff v5 与 cases v2。保留 payroll_daily_rates（日薪标准）、payroll_unbind_rulings（按人日裁定）、payroll_adjustments（补贴与扣款，保留作废记录）。保留 payroll_daily_marks、payroll_stage_settings、payroll_lead_configs，v3 增加 pay_mode 和 payroll_lead_daily_marks。`payroll/schema.py` 与 `deploy/check-db-modules.sh` 复用契约。
- app.py 注册 payroll/routes.py。管理端 `#/payroll` 使用 `/api/payroll` 下的 GET periods、report、employees/<profile_id>/days、leads/<lead_id>/days、export，PUT rulings、marks、lead-marks，GET/PUT stage-settings、lead-configs，POST adjustments、adjustments/<id>/void。GET/POST rates，GET rates/template，POST rates/import 由 payroll/rates.py 复用 core/spreadsheet 完成模板和整批校验。
- 员工在 `#/my-profile` 使用 GET `/api/staff-portal/payroll` 查看本人可选周期、汇总、逐日明细和调整原因。auth、staff.accounts 与 staff.attribution 约束会话、访问期限、黑名单及档案归属。
- payroll/calc.py 从 staff.attribution 获取档案和正式绑定，复用 cases.analytics、cases.stages.matcher 和 cases.rules.interval_tier 逐日计算。payroll/reports.py 提供按员工、组长和国家分币种汇总及四页 Excel 导出。周与半月仅为查询筛选，规则变动会影响历史显示。无工资结算状态、快照或后台发放任务。口径见 DATA_SPEC.md。

## 员工独立入口
个人工号仅从 /empleado 登录，管理和工作账号使用 /panel。共用 POST /api/auth/login 限流，密码正确后才判定入口，拒绝时不轮换会话。首次改密前禁止访问个人资料。花名册和我的员工仅对在职者提示未建个人账号或待改密、缺证件指纹或密文或正面照。组长只接收待办布尔值，不得下发证件资料。
