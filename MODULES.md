# Pagoserve 模块与发布检查

应用沿用 Flask、PostgreSQL、Nginx 和现有监控进程。代码按职责拆分，共享同一套部署环境。模块之间仍可能通过数据库、配置和请求互相影响。

## 当前边界

| 功能 | 维护入口 | 变更时联测 |
|---|---|---|
| 应用启动、会话、旧业务路由 | app.py | 登录、账户归档、报表与业务策略 |
| 时间、HTTP 参数、错误处理 | core/time_utils.py、http_utils.py、errors.py | UTC 存储、委内瑞拉日期边界、分页、单价和错误响应 |
| 维护命令和后台任务 | cli.py、worker.py | 旧命令入口、信号退出、单实例、缓存清理 |
| 数据库和认证 | database/、auth/ | 连接回收、锁顺序、最小权限和密码校验 |
| 团队统计 | reports/team_summary.py | 查询次数、团队归属、金额和导出 |
| 授权写入、审计与撤权 | account_grants.py | 组长、Data Agent、档案解绑、监控接收人 |
| 报表范围与导出授权 | access_policy.py | 报表、Excel、跨团队隔离 |
| 业务配置、国家线路 | business_policy.py | 路由、分机、额度与结算 |
| 员工档案 | staff/api.py、routes.py、directory.py、bindings.py、schema.py | 同一账户唯一、每人两户、并发、审批和撤权 |
| 证件 | staff/documents.py、photos.py | 仅系统管理员、密钥缺失、无效文件、脱敏和审计 |
| 员工档案页面 | static/js/staff.js、static/js/staff/ | 点击加载、管理端与组长端、证件按需读取 |
| 短信 | sms_numbers.py、sms_audit.py、sms_billing.py 及 app.py 发送流程 | 批量与重试、额度、价格快照、结算 |
| 邮件 | mail_guard.py、ses_feedback.py 及 app.py 邮件路由 | 离线模拟频率、授权、回执与暂停保护 |
| 电话与报表同步 | infinity_archive.py、report_refresh.py | 话单时间、分机归属、重复统计 |
| 心跳和提醒 | work_watch.py、scripts/idle_intervals.py | 在线状态、警告统计、管辖范围 |

## 依赖和维护入口

app.py 负责组装服务并保留公共助手的旧名称。向子模块显式传入所需回调，禁止传递整个应用模块。core、reports、database 和 auth 可单独导入，导入时不得加载 app、连接数据库或启动线程。

维护命令可用 `python cli.py <命令>` 或原有的 `python app.py <命令>`。两个入口共用应用初始化和命令分发，执行命令时强制关闭 Web 内嵌后台任务。独立后台任务由 worker.py 运行。

- `audit-routes`、`audit-infinity [YYYY-MM-DD]`、`watch-work`、`scan-work` 要求 SMS_DB_MODE=runtime。运行账户不做 DDL。
- `sync-infinity` 和 `sync-ses` 会同步外部服务，离线测试仅用模拟依赖。
- `import-mail-permissions` 从标准输入逐行读取 JSON，使用维护账户，跳过表结构初始化。

## 新功能如何接入

- 每项独立业务建立自己的目录、接口、数据访问、页面及测试。应用入口负责注册和传入依赖。业务模块避免反向导入 app 或启动后台进程。
- 权限校验保留在后端。账户授权与员工解绑共用同一事务，失败一并回滚。其他业务模块通过员工模块公开函数访问绑定，证件只走独立管理员接口。
- 页面通过入口异步加载。更新文件时同步修改上级 import 地址中的版本和模板中的入口版本，避免浏览器缓存混用。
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
python -m unittest test_group_lead_browser test_work_watch_browser test_work_watch test_user_archive
node --test tests/test_*.js
```

GitHub 工作流 voice-tests.yml 检查依赖、业务策略、JavaScript 及话务回归。浏览器测试目前在本地运行。正式发布仍需单独验收，源码测试无法证明生产配置正确。

## 后续拆分顺序

1. 先抽离用户管理、批量创建与导出页面，保留现有 API 和角色判断。
2. 员工综合报表提取一套查询、排序和导出逻辑，核对相同范围的账号集合和金额。
3. 短信、电话和邮件分别抽离发送与回执流程。分批验证幂等性、历史快照及计费，不在一次发布中同时改写三条线路。
