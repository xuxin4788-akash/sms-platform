# 第二批数据库加固

本批只交付代码。部署、环境变量变更和数据库准备均需另行人工执行。没有历史业务数据回填。

## 连接与事务

- 每个进程按需建立独立连接池，PG_POOL_MIN 默认 1，PG_POOL_MAX 默认 4。先按实际工作进程、监控和维护任务合计最大连接数，预留 CSV 独立连接及管理连接。容量须满足 1 ≤ MIN ≤ MAX。池满最多排队 5 秒。不要绕开 connections.borrow / release 直接租借。
- 建连保留 DSN 的 search_path，强制 UTC。语句默认 15 秒，等待锁 5 秒，事务内空闲 30 秒。报表和导出的长查询在事务内放宽到 60 秒。跨事务任务在等待外部服务前应结束数据库事务。检验超时或断连后，先核实外部受理状态，再决定是否重试。
- 事务锁用于联系人和短信保留清理。短信回执、邮件队列和自动重算使用会话锁，保留原键值。会话锁解锁前回滚，无法确认解锁时销毁连接。所有用户行锁按用户 ID 升序。证件读取保留管理员及会话检查，查看仍写访问审计。

## 通道凭据

- 先备份现有配置。在隔离副本验证 deploy/provider-secrets.sql。原有 PostgreSQL VARCHAR(255) 可能无法容纳密文。维护时由表所有者事先执行该幂等扩容脚本，只扩展存在的目标列到 TEXT。脚本需要短暂表锁，锁等待上限 5 秒。无需改变 sms_runtime 权限。应用运行时不执行此脚本。
- 使用独立的 32 字节随机密钥，以 64 个十六进制字符提供给 PROVIDER_SECRET_KEY。应用和监控必须一致，禁止复用 STAFF_DOCUMENT_KEY 或 EXTENSION_KEY。密钥存入独立密钥库，保留离线加密备份和密钥版本。不要在 Git、日志或终端输出密钥。
- 未设置密钥时可读取旧明文，保存非空新凭据返回 503，Infinity 刷新的令牌仅留进程缓存。开启密钥前须确保所有读写进程均已支持双读。运行模式启动时检查存量密文。密钥缺失、错误或密文损坏时停止启动，避免使用错误凭据。旧明文以 enc: 开头会被识别为受保护格式，切换前按前缀核实是否有冲突。
- 现用邮件密码列是 email_config.password。扩展安装有 smtp_password 和 imap_password 时分别处理。当前版本没有新增 IMAP 收信业务。短信管理接口沿用原管理员响应契约，静态加密不替代 HTTPS 和管理员授权。保存配置或刷新令牌时加密相应字段，未重新保存的旧记录及旧备份仍可能含明文。
- 不要把新密钥直接换成另一把。先验证恢复副本，若需轮换，另行制定受控迁移计划。既有数据库和独立密钥需分开保存。

## 隔离恢复验证

在隔离的恢复库中，仅取已加密字段，按每行“表名.列名、一个制表符、完整密文”的格式，通过管道送入校验程序。预期条数应来自独立备份清单。以下示例只读，要求恢复库连接已由隔离环境配置。先确认没有生产数据库连接信息。密钥由隔离密钥库注入。禁止启用命令跟踪或记录管道内容。

```bash
set -euo pipefail
: "${RESTORED_DB:?}" "${EXPECTED_ENCRYPTED_FIELDS:?}"
psql -XqAt -v ON_ERROR_STOP=1 -F $'\t' -d "$RESTORED_DB" <<'SQL' | python3 -m database.provider_secrets --expected "$EXPECTED_ENCRYPTED_FIELDS"
BEGIN READ ONLY;
WITH items(field, value) AS (
    SELECT 'sms_api_configs.api_pwd', api_pwd FROM sms_api_configs
    UNION ALL SELECT 'voice_configs.voice_accesskey', voice_accesskey FROM voice_configs
    UNION ALL SELECT 'voice_configs.voice_token', voice_token FROM voice_configs
    UNION ALL SELECT 'email_config.password', password FROM email_config
    UNION ALL SELECT 'email_config.smtp_password', to_jsonb(e)->>'smtp_password' FROM email_config e
    UNION ALL SELECT 'email_config.imap_password', to_jsonb(e)->>'imap_password' FROM email_config e
)
SELECT field, value FROM items WHERE value LIKE 'enc:%';
ROLLBACK;
SQL
```

验证程序只输出成功条数或失败提示。数量为 0 时无法证明密钥可用，应使用隔离模拟数据验证。校验可以验证字段类型、密钥和密文完整性，不能代替整个备份的校验和及恢复演练。

## 回退

先在隔离环境核实回退镜像。撤回数据库锁及连接池改动时，应用与监控一同回到 0679cf5，保留 PROVIDER_SECRET_KEY、原配置和已经扩容的列。不要恢复旧业务库、缩短字段或重算历史账单。有任何密文时不可直接回退到 c46dd5f。只有确认从未落盘密文时才可撤回凭据兼容提交。回退后复核邮箱暂停、账号范围、计费摘要和同步任务。
