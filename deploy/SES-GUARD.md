# SES 还款通知上线检查

本变更不会解除 AWS 或管理员暂停。旧队列没有授权快照，不能用于恢复补发。先在独立库演练，生产需单独批准。默认按一个部署、一个 AWS 账号、一个 SES 区域、一个配置集设计。

## 迁移与隔离

1. 在原版本暂停 SMTP，等待在途请求完成，记录 UTC 时间、待发数量和原版本。备份数据库。保留所有历史禁发记录，单独封存积压任务。确认旧 worker 全部退出后再切换版本，避免旧逻辑跳过检查。暂停期间不要清空 SMTP 配置，空配置可能进入原有模拟模式。
2. 安装 requirements.txt。PostgreSQL 按项目既有迁移流程以维护身份执行 `SMS_DB_MODE=migrate python app.py`，按原流程在应用库执行新版 deploy/runtime-grants.sql，再启用 sms_runtime。该脚本包含其他业务授权，先检查目标库和差异。SQLite 仅测试，要求 3.35+。新表和索引会增加迁移时间，先在副本测锁等待。Web 运行身份只读 email_permissions、email_loan_holds。
3. 设置 `SES_GUARD_REGION=us-east-1`、`SES_CONFIGURATION_SET`、`SES_FEEDBACK_TOPICS`（完整 SNS ARN，逗号分隔）、固定随机 `FLASK_SECRET_KEY`（至少 32 字符）、公网 HTTPS `SHORT_LINK_BASE_URL`。密钥轮换会影响已有退订链接。设置已审核的固定模板，逐一核对每个 APP 发信身份、MAIL FROM、SPF、DKIM、DMARC 对齐及实际邮件头。
4. SES SMTP 主机自动启用严格检查。经自定义代理转发 SES 时设 `MAIL_REQUIRE_PERMISSION=1`，并验证代理保留配置集与消息标签，使用 SES 标准端点优先。非 SES 中继默认保留原授权流程，禁发名单和 SMTP 重试规则仍适用。不要通过切换通道绕过暂停。默认冻结 icloud.com、me.com、mac.com，`MAIL_HELD_DOMAINS` 仅匹配列出的完整域。其他 Apple 托管域和历史拒收地址需另行核实和隔离。管理员测试仅开放 `MAIL_TEST_ADDRESSES` 明列的内部邮箱，同样检查禁发和区域状态。
5. SNS 主题只允许指定账号的 SES 发布，订阅 HTTPS 的 /api/email/sns/callback，关闭原始消息投递，启用签名版本 2。配置集向白名单主题发布 SEND、DELIVERY、BOUNCE、COMPLAINT。检查订阅确认、死信队列、失败告警及真实端到端回执。订阅确认使用 AWS SDK，应用角色按需授予 sns:ConfirmSubscription。入站回复使用独立路由和独立主题，见下节。
6. 使用工作负载身份和 SDK 凭证链，确认与 SMTP 属于同一账号。同步身份需要 ses:GetAccount、ses:ListSuppressedDestinations、ses:GetConfigurationSetEventDestinations。首次全量运行 `docker compose exec -T app python app.py sync-ses`。在部署目录由外部调度器每 10 分钟运行一次，禁止重叠，非零退出告警。逐页累加禁发，失败从首页安全重扫，不自动解除。非 HEALTHY、不可发送、事件目标不完整、同步失败或超过 30 分钟无成功同步均不放行。AWS 端目标配置正确仍需人工验证 HTTPS 订阅和回调链路。
7. 脱敏复核过去的退信和投诉，按可信来源补录，不从汇总数字推算具体邮箱。确认反馈延迟、死信、待审未知结果及未关联事件有人值守后才考虑小流量验证。待 AWS 正式恢复并完成业务审批，先用内部地址，不重放历史队列。

## 管理员频控和客户回信

- 在邮件 SMTP 配置页单独保存「Frecuencia por dirección de correo」。普通邮件按规范化后的邮箱在滚动 24 小时内限制 1–3 封，另设 1–24 整小时最小间隔，默认 1 封、4 小时。两项同时满足才放行。3 封和 4 小时表示最早可在第 0、4、8 小时提交，第 4 封最早到第 24 小时。预览、入队和提交前均读取规则，修改不会清空历史。被拦截的任务不会等到次日补发。新规则沿用严格模式发信路径，非 SES 中继需启用 MAIL_REQUIRE_PERMISSION。借款人和合同仍用于还款状态和授权。
- 已部署上一版 P0 表的环境不需要新增表或授权。更新应用镜像、Compose 环境变量、静态 JS 及模板，保持暂停直到验收。单独设置 `SES_INBOUND_TOPICS` 为 SES 收信规则实际发布的完整 SNS ARN（多个用逗号分隔，同 SES_GUARD_REGION）。使用独立收件主题，仅允许本账号 SES 发布。订阅 HTTPS `/api/email/inbound/sns`，关闭原始消息投递，保留完整 MIME。不要将收件主题加入 SES_FEEDBACK_TOPICS。未配置时保留旧收件功能，不发额外额度。配置后拒绝错误主题或无效签名，切换前先核对所有现有收信主题，以免漏收。
- 有效来信需通过 SNS 签名及 SES DMARC、垃圾邮件、病毒检查，有 Message-ID、回复头和正文，发件邮箱和实际收件邮箱须匹配历史已发送记录。排除带自动回复、群发或投递报告标记的邮件。每封去重后的有效回复在收到后 24 小时内可供同一发件邮箱向该客户单独立即回一封。多收件人任务不使用此额度。不会自动发送，也不会解除退订、禁发、还款、授权、模板或人工暂停。回信占用独立额度，普通邮件最小间隔从最近一次提交起算。4xx 仅原任务可复用已领取的额度。已领取但结果未知时不自动归还。
- 脱敏核验时检查 email_feedback_events 中 CustomerReply 数量，以及按 `email_frequency.scope='reply:' || event_key` 关联的使用次数。先在测试环境用有效收件通知和重复通知验收。原有普通禁发、退信及系统运行检查仍适用。

## 业务系统接入

从权威贷款系统单独运行 `python app.py import-mail-permissions < snapshot.jsonl`。使用已经迁移的数据库及独立维护凭证，不把写权限授予 Web。逐行提交，错误时退出，修正后可重放。输入含个人信息，使用受限管道，禁止记录正文或提交真实数据。每个 contact_id 仅允许一个当前贷款，存在歧义时发送 hold。以下时间和 ID 只示意结构。

```json
{"contact_id":123,"email":"customer@example.org","borrower":"opaque-borrower","loan":"opaque-loan","scope":"loan_reminders","status":"due","verified":true,"opted_in":true,"evidence":"audit-ref-001","as_of":"2026-12-18T00:00:00Z"}
```

- 上游保存所有权验证、授权来源、时间、条款版本、通知范围与撤回证据。evidence 必须能追溯原件。borrower 和 loan 在所有团队采用相同的稳定标识。导入器校验字段和联系人匹配，不能自行核实证据真实性。
- 每 5 分钟更新有效授权并在结清、争议、撤回或还款处理中即时推送 paid、disputed、revoked 或 hold。旧时间戳不能覆盖同一联系人较新的状态。撤回额外禁发邮箱。导入失败立即暂停和告警。仅 due、明确验证和授权、证据齐全且 15 分钟内的记录可用。状态变化到平台接收之间存在延迟，已提交 SMTP 的邮件不能撤回。
- 普通邮件按收件地址跨团队滚动计数，按 SMTP 领取时占用额度。待发有效期 1 小时。提交前再次核验，缺授权、模板变化、地址变化或超期均拦截。频控不覆盖短信与电话。邮箱满首次冷却 72 小时，第二次 7 天，第三次转人工。HM08、策略拒收、投诉、永久退信及验证拦截需人工复核。后台只能移除无其他有效限制的手工禁发。
- SMTP 明确 4xx 有界退避，5xx 和结果未知停止自动重试。超时、进程异常及未知结果需按 SES 消息标签核账，禁止直接重发。SNS 事件不冲销原提交费用。签名异常返回 403，持久化失败返回 503。SES messageId 和 platform_record 通过带标签的事件关联，旧通知无标签时保留未关联记录。

## 只读核验与回退

```sql
SELECT checked_at,state,scanned FROM email_guard_sync ORDER BY checked_at DESC;
SELECT reason,count(*) FROM email_recipient_blocks
 WHERE expires_at IS NULL OR expires_at>CURRENT_TIMESTAMP GROUP BY reason;
SELECT kind,subtype,count(*) AS events,count(DISTINCT email) AS recipients,
 count(*) FILTER (WHERE record_id IS NULL) AS unlinked,max(received_at) AS latest
 FROM email_feedback_events WHERE received_at>CURRENT_TIMESTAMP-interval '24 hours' GROUP BY kind,subtype;
SELECT count(*) FROM email_records r LEFT JOIN email_dispatch d ON d.record_id=r.id
 WHERE r.status='pending' AND (d.valid_until IS NULL OR d.valid_until<=CURRENT_TIMESTAMP);
```

核对监控区域和 UTC 时间。若反馈中断、出现禁发后重复提交、贷款状态源异常或指标恶化，立即暂停 SMTP，停止队列，保留事件和禁发数据。回退应用时保持旧发信逻辑关闭，暂停旧版未验签的出站回调入口并保留 SNS 重试和死信。不要删表或覆盖退订记录。上线前归档实际版本、日期和验收证据。

离线验证使用独立测试库和 `PYTHONPATH=.:tests python -m unittest test_email_frequency_policy test_ses_policy test_email_policy test_mail_billing_policy`。设置 TEST_POSTGRES_URL 才会运行 PostgreSQL 用例。测试不会调用真实 SMTP 或 AWS。
