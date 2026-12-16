# DATA_SPEC.md — 数据口径规范（供 AI / 管理者核算、对账、审计使用）

本文件是平台所有可统计数据的**计算口径唯一权威定义**。任何 AI、报表、对账、计费核算都必须依照本规范运行，避免因口径不一致产生矛盾数字。所有口径均与实际代码（app.py）核对一致。

> 使用约定：读本规范时若某接口返回字段与本文冲突，以**实际代码为准**并更新本文。

---

## 0. 权限作用域（所有统计的"看得到多少"前提）

**账号归档**：单个和批量删除均保留 `users.id`、用户名、国家及 `team_creator_id`，记录 `deleted_at`（UTC）和 `deleted_by`，停用登录并释放分机。归档账号保留原用户名，不可通过普通编辑重新启用。用户名仅在未归档账户间唯一（含停用账户）。同名新建账户使用独立 ID，历史数据、授权、分机和结算归属仍按原账户 ID 区分。用户管理、权限管理、用户导出及当前成员数排除归档账号，普通停用账号仍保留。团队历史统计、用量和结算保留归档账号的业务记录，仍按原计费规则计算。归档不改动历史 `created_by` 或既有未分配数据。

数据列表与统计接口按当前登录用户 `role` 裁剪可见范围。

| 角色 | 可见范围 | SQL 形态 |
|------|---------|---------|
| `admin`（系统管理员） | 全系统所有行 | 无额外过滤 |
| `team_admin`（团队管理员） | 自己 + 自己 `team_creator_id` 下的所有成员 | `created_by IN (SELECT id FROM users WHERE id=? OR team_creator_id=?)` |
| `team_member`（团队成员） | 仅自己的行 | `created_by = ?` |
| `data_agent`（只读） | 仅授权报告中的有效同团队员工，逐项授权 | `access_grants` 关联查看者、团队管理员和员工，按业务过滤 |
| 自定义角色 | 等同 member，除非勾选了团队级菜单权限（由 `role_permissions` 驱动） | 同上 |

> 角色解析唯一入口：`get_me` 读 `role_permissions`。`team` 过滤（按 team_admin）与 `sender` 过滤（按单账号）都会通过 `_resolve_team_scope_filter` 收敛到当前角色可见范围——超出即被钳制。

---

## 1. SMS（短信）

### 1.1 核心对账口径（`/api/sms/statistics` + "Conciliacion con operador"）
对账视图**只统计真实到达运营商的记录**，用 `api_msg` 排除模拟发送（`NOT LIKE '%simulado%'`）。

| 指标 | 口径（逐行判定） |
|------|-----------------|
| `submitted`（已提交/受理） | `api_code = 0` **且 `status NOT IN ('pending','verifying')`**（运营商明确受理；未提交/结果未知不虚增） |
| `delivered`（已送达） | `status = 'delivered'`（最终状态 DR=1） |
| `in_flight`（发送中） | `status = 'sent'`（已受理，DR 未回执） |
| `rejected`（被拒） | `status='failed' AND api_code > 0`（提交时被拒；`NULL` 自动排除） |
| `failed`（失败） | `status = 'failed'`（包括提交拒绝和受理后送达失败） |
| `pending`（待发送） | `status = 'pending'`（已入队或提交中，尚未持久化结果；单独展示） |
| `verifying`（待核实） | `status = 'verifying'`（结果未知：超时/连接异常/运营商漏回号码/无 msgid；**占用额度，禁自动重发**；单独展示） |
| `simulated`（模拟） | `api_msg` 含 `simulado` |
| `total` | 该范围内所有真实记录（排除 simulate） |
| `delivery_rate`（送达率） | `delivered / submitted`，即**累计已送达 / 累计已受理**（不含 in_flight，因为尚未回执） |
| `billing_parts` | `SUM(billed_segments)`（按 `sms_attempts` 中每次实际提交的分片数求和，含拒绝、超时和重发） |

### 1.2 时间口径（对账日分界 `report_tz`）
- `carrier`：**UTC+8（北京时区）**，与运营商 Rileci 日报严格一致。
- `local`（**默认**）：业务本地时区 **America/Caracas（委内瑞拉，UTC-4，2007 年起无夏令时）**——全系统所有面板/统计/记录/结算默认按委内瑞拉当地日。
- `utc`：UTC。
- 日期字段统一归一化为 `YYYY-MM-DD`；`date_from`/`date_to` 相互包含；日期反转自动纠正。

> **全系统时区统一（2026-12 起）**：`report_tz` 默认 `local`；`REPORT_TZ = 'America/Caracas'`；“今日”配额计数、SMS/邮件记录列表日期过滤（`ve_day_utc_bounds`：委内瑞拉日历日 ↔ naive UTC 边界，本地 00:00 = UTC 04:00）、结算/活动/团队统计/语音/网络电话等全部以委内瑞拉当地日分界；前端时间渲染固定 `APP_TZ='America/Caracas'`，不再依赖浏览器时区。存储列仍为 naive UTC。

> **Python 侧时区硬规则（2026-12 全量整改）**：**存储/写库一律 naive UTC**（SQL 用 `datetime('now')`/`CURRENT_TIMESTAMP`，Python 用 `datetime.utcnow()`）；**“VE 今日/近 7 天”基准一律 `datetime.utcnow() - timedelta(hours=4)`**；**禁止 `datetime.now()`** 在业务基准或写库中使用（它取服务器本地时间，随部署区域漂移：UTC+8 服务器上 `datetime.now()-4h` 实为 UTC+4，与 VE(UTC-4) 差 8 小时、造成跨日错乱）。已修复：仪表盘 KPI/趋势（`datetime.now()+_py_offset`→utcnow）、员工业绩统计 cutoff/30 天窗口、`_today_range_sql`、DR 轮询窗口、auto-clear 定时（按 VE 日运行）、email 入队/suppression/config updated_at。回归护栏：`tests/test_timezone_audit.py` 扫描模块源码，发现 `datetime.now()` 用于写库或统计基准即失败。

### 1.3 顶部 KPI 与"今日发送"
- 有日期/账号过滤 → 直接取对账块数字。
- 无过滤 → `Enviados Hoy` = 所选 report_tz 下**当日被受理（`api_code=0` 且 `status NOT IN ('pending','verifying')`）**的条数。
- 顶层 KPI 与对账面板**使用同一组数字**（历史曾出现"成功率口径不一"问题，现已统一）。

### 1.4 计费口径（分 national x billed_segments）
- 新版提交和重试按本次实际通道国家取启用的国家单价，未配置时取该通道单价，无正价时沿用全局默认价。本轮 MX 为 0.004 USD/段，PE 为 0.010 USD/段。预览与提交校验同一价格，价格变化需重新预览。
- 预占事务将通道、国家、整数微美元单价及最终文本段数写入 api_config_id、billing_country、billing_micros、billing_parts。重试将旧快照随旧尝试归档。sms_billed_attempts 供费用计算使用，普通 sms_attempts 不暴露价格。无快照的旧尝试沿用按账户国家解析价格的旧规则，不回填。汇总时先合并同账户的旧价费用与逐次快照金额，再按原规则舍入。混合单价仅作展示。供应商报告段数不用于正式账单。
- **计费量** = 对每个号码的每次实际提交，按最终下发文本的分片数累加。例：一个两段短信被拒后实际重发一次，计 4 段。送达回执、重复点击被拦截、模拟、未提交的排队任务均不产生额外费用。
- **计费依据**：`sms_attempts` 只读视图对全部历史及新数据即时重算。**只有运营商实际收到请求的提交才计费**：`status IN ('sent','delivered','failed')`（明确受理/送达/拒绝），或 `status='verifying' AND api_code=-2`（**响应超时**：已提交后等待响应超时，含 ReadTimeout）。**建立连接超时（ConnectTimeout，-3）、连接失败（-3）、意外异常（-4）、运营商漏回号码（0/NULL 无 msgid）、pending 排队中一律不计费**，计入 `unproven`——即便历史行被写入过 `submitted_at` 也不计费（该列仅供展示时间戳，不再驱动计费）。对账 `billable_attempts` 表示计费次数，`submitted` 仍表示受理数。`-3/-4` 返回路径由 `not_submitted` 标记，`record_submission` 不再写入 `submitted_at`，与视图口径双保险。每日发送限额计算不变（见 §9，`failed` 计当天已用）。
- **历史重发**：每次重试原子地把上一次明确拒绝归档到 `retry_history`。视图按原提交时间展开，缺失时依次用发送时间、原创建时间。无法恢复的旧重试不推算。视图中 `id` 沿用原记录，`retry_index` 为 0 表示当前记录，正值为归档顺序。历史原表不复制，不会重复发送或扣费。
- **停用通道/停用账号**：`sms_api_configs.is_active=0` 的通道对发送路径不可见（`get_sms_config_for_country` 只返回启用行；存在停用行时发送返回 503 "canal desactivado"，超管也不会静默降级到 simulation）。`users.is_active=0` 的账号无法登录发送，后台 pending 恢复线程也跳过其整组记录，不调用运营商。
- **历史自动重算**：启动时后台线程按当前语言分片规则（见下）对全部历史重算一次 `billed_segments`，用 `system_settings['sms_billing_rule_version']`（当前 `v6-approved-latin-160-spanish-cjk-70`）做版本哨兵——同一版本只重算一次，重算本身幂等（仅更新变化的行，重复执行金额不变）。PostgreSQL 下多 worker 用 advisory lock 保证只有一个实例重算。超管仍可随时手动调 `/api/sms/recompute-billing` 强制重算。
- **结算**：`sms_total` 为实际计费尝试数，`sms_segments` 为计费分片，`sms_segments_sent` 仅为发送成功部分。账户金额按分片乘单价保留两位后汇总。历史无主短信按原集中池定价规则单列 `unassigned_sms` 并计入平台总额，不分摊给账号。
- 语言分片规则 `sms_billing_class` + `sms_billing_segments`：
  - `latin`（英文/印尼/纯 ASCII 西语，无重音）：单条 ≤160，拼接 153。
  - `cjk`（含 CJK）/ `spanish`（含重音西语字符）：单条 ≤70，拼接 67。
- **语言类与长度均取"实际下发文本"**（`sms_billing_segments_short(sent_msg, ...)`）：计费按 GSM 归一化、支付短链缩短后真正下发的 `sent_msg` 来定档和算长度。
  - 员工输入带重音（如 `María`）但归一化后变纯 ASCII（`Maria`）→ 实际下发为 latin → 走 **160/153** 档，**不因"原文有重音"而按 70 收费**。
  - 仅当非 ASCII 字符在归一化后**仍然保留**（如真·CJK）时，才走 70/67 档。
  - 历史记录可用 `/api/sms/recompute-billing` 按此规则重算（`sms_records.content` 本就是归一化文本）。

### 1.5 短信内容字符数口径（char_count）
- **计数单位**：Python `len(text)`，即 **Unicode 码点数（1 个汉字 / 1 个西语字母都算 1 个字符）**，不是字节数，也不是 GSM 编码位数。
- **区分两种字符数**（二者可能不同）：
  | 口径 | 取值 | 用途 |
|------|------|------|
| 原始字符数 | `len(原始内容)`（用户输入/模板，含重音） | 仅展示用；**不再**决定计费（见 §1.4，语言类改由下发文本定） |
| 下发字符数 `char_count` | `len(normalize_sms_text(内容))`（GSM 归一化、支付短链缩短后的实际下发文本） | 同时用于**定语言类**与算**分片数/计费长度** |
- **归一化影响**：`normalize_sms_text` 把重音西语字符转写为 ASCII（á→a、ñ→n、¿¡去除等），无法映射的非 ASCII 字符丢弃，因此**下发字符数可能小于原始字符数**（丢弃字符）或相等（纯 ASCII 时一致）；不会变大（当前映射均为单字符替换）。
- **与分片关系**：`char_count` 对照语言类阈值（latin 160/拼接 153；spanish/cjk 70/拼接 67）算出 `billed_segments`，公式 `ceil(n / 阈值)`。
- **数据来源**：`POST /api/sms/check-charset` 返回 `char_count`（=下发字符数）；历史记录 `sms_records.content` 存储的就是实际下发文本，字符数可对其 `len(content)` **实时计算，无需额外存储列**。
- **注意**：`char_count` 统计的是码点，不等同运营商按 GSM 7bit/UCS-2 的**编码单元**计费（如 GSM 扩展字符 `^{}\[~]|€` 各占 2 个码元）；本平台当前归一化后下发内容基本落在 GSM 基本字符集，故以码点数近似编码长度，如后续允许扩展字符需按 GSM 码元另行折算。

### 1.6 状态流转
`sent`（受理）→ `delivered`（送达）｜ `rejected`｜ `failed`｜ `simulated`。`billed_segments` 在发送时就地计算并存储，后台 `/sms/state` 轮询回执更新状态。

---

## 2. 电话（`/api/voice/records` + `/api/voice/statistics`）

| 指标 | 口径 |
|------|------|
| `today_calls` | `date(initiated_at)=今天` 的记录数 |
| `total` | 范围内总数 |
| `completed` | `status='completed'` |
| `failed` | `status IN ('failed','no-answer','busy','canceled')` |
| `pending` | `status IN ('pending','initiated','ringing','answered')` |
| `total_duration` | `SUM(duration)` **仅 completed**（秒） |
| `answer_rate` | `completed / total * 100`（1 位小数） |
| `configured` | 账号国家是否有启用的真实供应商配置 |
| `provider` | `infin8linx`（真实）/ `simulation` |
| `can_call` | 未配置或 simulation 时 true；infin8linx 时必须有固定分机 `extnumber` |

**作用域**：admin 全量；team_admin 自己+团队成员；member 仅自己。

---

### 2.1 Infinity 后台三张复现表（Infinity 归档，`/api/voice/cdr` `/api/voice/extension-stats` `/api/voice/extension-summary`）

三张报表统一按当前国家、域名和 AppID 对应的 infinity_cdr 归档查询。按已存 UTC 开始时间换算 VE，截止时间 through_ve 为开区间。今日未同步部分在页面及导出中标记，刷新只重读归档。归档单次超过 50000 条要求缩小范围。已有同步进度但所选来源未成功时显示错误。完全早于归档起点的时段使用 GetBill，归属标记无历史快照；跨起点需分开查询。尚未启动任何同步的旧安装实时查询也按通话开始时的快照归属。绑定生效时刻包含在内，解绑时刻不包含在内。跨换绑时刻的通话按开始时间归属，迟到话单同样处理。下述运营商分页、缓存和刷新规则仅适用于实时路径。

| 表 | 端点 | 聚合粒度 | 接通判定 | 时长口径 |
|----|------|---------|---------|---------|
| 呼叫记录 | `/api/voice/cdr` | 每一通原始话单 | `answertime` 非空=已接通 | `espera_seg`=应答时间−呼叫时间（HH:MM:SS 展示；未接通时=结束时间−呼叫时间；均缺失时回退 `duration`）；`duracion_seg`=billsec（通话，未接通显示 −） |
| 通话统计 | `/api/voice/extension-stats` | 日期×分机 | `answertime` 非空=已接通 | `duracion_total_seg`=Σ billsec（显示为 秒 + HH:MM:SS） |
| 话单分机 | `/api/voice/extension-summary` | 分机（默认 VE 当天） | `answertime` 非空=已接通 | `duracion_total_seg`=Σ billsec；`last_active`=最近一次 `starttime`(VE)；`recorded_count`=有 recordfilename 的话单数；`today_*`=VE 日历日今日 |

**时间口径（2026-12 统一）**：与第 2 节平台内电话相反，这三张表的**话单来自 GetBill**，以 **委内瑞拉日历日（America/Caracas，UTC-4）** 为展示日界。原始时间统一经 `parse_infinity_time` 识别来源时区（naive → `INFINITY_CDR_TZ_HOURS` 默认 +8；`T`/`Z`/`+00:00` 显式时区按字面）→ `_voice_ts_to_ve` 转 VE naive 字符串展示。`_voice_cdr_window` **精确计算**运营商查询窗口：VE 日历日 `[00:00:00, 24:00:00)` → 换算为 Infinity 服务器本地时间戳（不再 ±1 天盲扩；仅裸日期 end 回踩 1 秒，秒级 end 保持含该秒）。日期入参支持：裸日期 `YYYY-MM-DD`（整日）、秒级 `YYYY-MM-DD HH:MM:SS`、浏览器省略秒格式 `YYYY-MM-DDT00:00`（`datetime.fromisoformat` 解析；前端 `normalizeCdrTime` 补 `:00`）；`date_from/date_to` 不传时：三张表统一默认 VE 当天，GetBill 请求传 `callmethod=0` 包含手拨及 API 呼叫。**行级过滤统一走 `voice_filter_bounds(date_from, date_to)`**（三个接口共用）：裸日期 end 回踩到 23:59:59（避免字符串比较时整日短于完整时间导致当天数据全被过滤）、`date_to < date_from` 抛 400、秒级 end 精确含该秒；返回 `'YYYY-MM-DD HH:MM:SS'` 对后再按 VE 时间比较（`_from_k <= ve_inicio[:19] <= _to_k`），即使运营商时区设置偏移，显示行也保持正确。呼叫记录按 `inicio` 倒序返回（最新在上）。**数据完整性**：单次 GetBill 拉取上限 `_VOICE_CDR_MAX_ROWS=50000`；翻页目标为运营商 `total`（`while len(items) < total`），超上限时中途 break 并置截断标志。响应中的 `truncated` 统一按循环后公式计算：**`truncated = provider_total > 0 and fetched < provider_total`**（不依赖 `min(total, MAX)` 边界——50,000 整 = false，50,001+ = true，分页提前返回空 = true），并返回 `provider_total`（运营商总记录数）+ `fetched`（实际拉取数），前端显示截断提示（缩小时间范围可避免）。**CSV 导出同样检查完整性**：`truncated` 时导出文件名追加 `_INCOMPLETO_{fetched}_{provider_total}` 并设置 `X-Export-Truncated`/`X-Provider-Total`/`X-Exported-Rows` 响应头，避免拿不完整数据当完整报表结算。**缓存（进程内 TTL + 双向内存上限，P1-02）**：同 (国家, 窗口, 分机) 组合 30 秒短缓存（`_voice_cdr_cache`，键含 country + 运营商账户配置标识 cfg_key，换配置不误用旧数据）；缓存写入口 `_voice_cache_set` 由 `threading.Lock` 保护，受**双向容量上限**约束——条目数 `VOICE_CDR_CACHE_MAX=64` + **聚合原始行数 `VOICE_CDR_CACHE_ROWS_MAX=200000`**（超限驱逐最大条目），**单次结果超过 `_VOICE_CDR_CACHE_SKIP_ROWS` 行不写缓存**（避免单条 5 万行 × 64 条的 320 万行理论峰值）；每次写入顺带 10 秒一次过期 GC + 最旧驱逐；CDR 回调到达时按国家失效对应缓存；手动刷新加 `refresh=1`（`force_refresh`）跳过缓存读取、重新拉取并更新缓存。**`truncated` 判定覆盖首分页空（P1-01）**：即使 `total>0` 但首分页拉取为空（运营商异常），`fetched(0) < total(>0)` 仍判 `truncated=true`——不完整报表必须能被识别，前端下载读 `X-Export-Truncated` 头并保留 `INCOMPLETO` 文件名。
**接通率**：`contestadas / total × 100`（2 位小数）。
**国家**：按 `country`（mx/co/pe/ar）选真实 `infin8linx` 配置；不传=自动挑第一个真实配置。
管理员从归档取得通话时的团队和员工快照。日期和分机统计额外按绑定状态、员工及团队快照拆行，分机卡片按非空号码去重。管理员按 team_id、account_id 组合筛选，详情继承行归属，CSV 与页面同口径。无快照、未分配及冲突分开显示。非管理员接口不包含归属、筛选选项或按员工拆分的统计。

**登录后只读**：CDR/统计/分机汇总均需登录。Data Agent 不可访问原始 CDR 报表及其录音接口。授权页的本地通话录音需同一员工同时授予通话和录音权限。授权页按员工 ID 和业务类型只读查询本地数据，短信使用 sms_attempts（含重试），电话使用 voice_records，邮件使用 email_records，新增联系人使用 contacts。按 created_at 筛选委内瑞拉日，未归属记录不进入个人报表。电话不等同于 Infinity GetBill；**分机账号页 `#/extensions` 需 admin**（扩展池管理、注册时间列 `created_at_ve`）；**录音接口 `/api/voice/cdr-recording` 需登录**（录音敏感，未登录前端隐藏操作列）。
**私密字段近似**：Infinity 后台"注册状态/分机密码/注册节点"为运营商私密字段，API 不可得，分机话务统计视图以活跃度近似（今日有呼叫=活跃）并在 UI 注明口径——不得将其表述为真实注册状态。

---

## 3. 历史费用

旧库保留原始记录、价格、历史分机及录音卷。结算按委内瑞拉日期筛选，按账号汇总原网页电话已接通记录的 cost。合计不大于零时沿用旧算法，按总接通秒数向上取整到分钟，乘以账号国家对应的历史单价。结果计入 `legacy_cost` 和总额。新库该项为零。历史记录不计入当前质检和动作次数。

---

## 4. 邮件（`/api/email/records` + `/api/email/statistics`）

### 4.1 状态统计口径
| 指标 | 口径 |
|------|------|
| `total` | 范围内总数 |
| `sent` | `status IN ('sent','simulated')` |
| `failed` | `status='failed'` |
| `pending` | `status='pending'` |
| `suppressed` | `status='suppressed'` |
| `success_rate` | `sent / total * 100`（1 位小数） |
| `configured` | SMTP 已启用且连接资料齐全 |
| `paused` | SMTP 配置已停用。拒绝新提交和测试发送，待发邮件保留，恢复后继续。暂停期间不生成模拟记录，不改变单价。 |

### 4.2 计费口径（facturacion **全局**，非按国家）
- **当前单价**由全局配置 `email_config.unit_price` 提供。新邮件提交 SMTP 成功后随 sent 状态保存本次使用的配置单价，`email_records.billed_micros` 以百万分之一美元为单位，0 表示实际零价。排队或失败重试时不锁定单价。
- **计费量**：**1 封 = 1 计费单位**（不同于 SMS 分片）。
- **可计费状态**：仅 `status='sent'`（**simulated/pending/failed/suppressed 不计费**，避免测试发送虚增）。
- **费用**为成功记录的单价之和。旧邮件无快照（NULL）时采用首次升级时的固定全局参考价 `mail_billing_baseline.micros`，无配置则为 0。该值不证明原始发送价格。升级不回填历史行，后续调价和暂停不改变已有费用。
- 邮件统计及团队汇总、Excel 按百万分之一美元汇总，团队表和导出单价为平均值。结算页保持按账户舍入到分再相加。日期仍按 created_at 的委内瑞拉自然日统计。

### 4.3 范围与过滤
- `scope`=own（仅当前账号）/ team（管理作用域）/ auto（按角色规则，默认）。
- 支持 `team`（team_admin 单元）/ `sender`（单账号）过滤，均钳制到可见范围。
- `#/email-records` 请求 own；`#/email-records-team` 请求 team。

---

## 5. 管理员用量（`/api/admin/user-usage`）

| 字段 | 口径 |
|------|------|
| `total_users` | 可见的未归档用户数 |
| `total_sent` | `status IN ('sent','delivered')` 的短信记录数 |
| `total_failed` | `status='failed'` 的记录数 |
| `total_all` | 所有短信记录数 |
| 团队汇总 | admin 看全部团队（按 team_admin 聚合，member_count = 成员数+自己，sent/failed/total，rate=sent/total）；team_admin 只看自己团队 |
| 时间过滤 | `date_from`/`date_to` 作用于 `sms_attempts.created_at`（各次提交的时间） |

---

## 6. 联系人维度活动统计（`list_contacts` + `contact_card` + `email_reply_contact_panel`）

**匹配键**：联系人手机号**尾 10 位**（`_phone_digits_tail`）与记录手机号尾 10 位精确匹配；邮件按**小写 email 与 `recipient_email` 匹配**。

**统计窗口**：**180 天**（`-180 days`，PG / SQLite 均一致）。

| 字段 | 口径 |
|------|------|
| `sms_count` | 180 天内该联系人的短信记录数 |
| `call_count` | 180 天内该联系人的语音呼叫数 |
| `talk_time` | 180 天内 completed 通话总时长（秒） |
| `email_count` | 180 天内发往该联系人邮箱的邮件记录数（按 email 匹配） |

来源：`contacts` 列表通过 SQL 子查询 LEFT JOIN `sms_records`（尾 10 位 LIKE 粗滤 + 精确匹配）、`voice_records`、`email_records`（按 LOWER(email)）聚合；`_contact_stats_map` 供面板/批量查询用。

> **联系人隔离**：`_contact_scope_for_group` 不再因联系人被加入团队共享群组而扩大范围，始终按角色账户作用域隔离（群组仅作普通过滤；群组本身仍团队可见/可用）。

---

## 7. 计费/结算汇总口（跨渠道）

| 渠道 | 单价来源 | 计费单位 | 计费状态 |
|------|---------|---------|---------|
| SMS | 国家价 > 国家 api 配置 > 全局默认 | `SUM(sms_attempts.billed_segments)` | 每号码每次实际提交，含拒绝、超时、实际重试 |
| 邮件 | 发送时的全局单价，旧记录按固定参考价 | 1 封 = 1 单位 | 仅 `sent` |
| Infinity | 运营商话单 price | 每通 | completed |
| 历史费用 | 见第 3 节 | 按账号汇总 | 只读 |

- 短信按**国家**分开配置与计价；邮件按发送时的**全局单价**计价（`#/email-pricing` 为统一计费页）。
- 所有只读统计必须用列名（PG RealDictCursor），禁止整数索引。

---

## 8. 工作质检 / 流程质检（`/api/admin/work-quality`，admin）

用途：检查员工是否跟进到位、承诺的下次跟进是否按时兑现（非内容合规质检）。

- **承诺字段（contacts 表）**：
  - `next_follow_up_at`：员工承诺的下次跟进时间（datetime；空值 = 无承诺/清除承诺）。
  - `follow_up_note`：承诺备注（≤500 字符）。
  - 两字段由联系人 create/update 读写，card/list 返回；前端编辑弹窗有"Promesa de proximo seguimiento"入口。
- **实际最近触达 `last_touch`（按联系人）**：
  - 限联系人所属员工本人。取 `sms_attempts` 与已匹配的 Infinity 话单（目标电话尾 10 位）及 `email_records`（小写邮箱）的最大时间。按委内瑞拉时间比较和展示。
  - 全部限制在 **180 天**窗口内（与第 6 节一致），无任何记录则视为未触达。
- **承诺分桶**（只看承诺时间与 `last_touch`，与活动窗口无关）：
  | 分桶 | 条件 |
  |------|------|
  | `promised_done` 已兑现 | 承诺时间 ≤ 现在 且 last_touch ≥ 承诺时间 |
  | `overdue` 已逾期 | 承诺时间 < 现在 且 last_touch < 承诺时间（或无触达） |
  | `upcoming` 待到期 | 承诺时间在未来 |
  | `no_promise` 无承诺 | `next_follow_up_at` 为空 |
  - `promised = promised_done + overdue + upcoming`；`overdue_rate = overdue / promised`。
- **活动窗口（只影响动作计数与"是否 inactivo"）**：`date_from`/`date_to`，默认**委内瑞拉当天**。与员工综合报表共用启用团队下启用且未归档的员工名单、短信尝试（含重试及模拟）、邮件记录和 Infinity 话单。电话仅计同步覆盖内、员工及团队快照匹配当前归属的记录，不叠加本地拨号。动作数不等同计费量。
- 无动作且当前分机、显式话机国家或区间内绑定快照对应的国家未完整覆盖所选日期时标记 `pending`，不计入无活动。其余零动作员工计入 `inactive`。
- **联系人停滞 `stale`**：在 `stale_days`（默认 7，可配）内无任何触达的联系人数；`stale_rate = stale / total_contacts`。
- **风险定级（账户）**：
  - 红：窗口内 `inactive`，或 `overdue_rate ≥ 0.30`，或 `stale_rate ≥ 0.50`。
  - 黄：存在 overdue 或 stale，或有联系人但无任何 upcoming 承诺。
  - 绿：其余（承诺按期 + 近期有触达）。
  - 待同步确认的零动作员工单列，承诺及停滞分桶仍显示。团队风险优先级为红、待同步确认、黄、绿。
- **返回**：`{teams, accounts, summary, date_from, date_to, stale_days}`；accounts 含至多 50 条 `overdue_list`（contact_id/name/phone/promised_at/overdue_days/note）；支持 `team=<team_admin_id>` 过滤。
- 口径注意：承诺及时性是**时点判断**（用查询当下时间），活动量是**区间统计**，两者时间口径不同，汇报时需区分。

---

## 9. 发送限额强制（SMS / 邮件）

- 短信和电话分别按团队勾选的国家授权。空列表或缺失列表均不授权。团队管理员账户国家不再决定员工线路，修改管理员国家不改写员工账户。单个、批量和 Excel 创建时，明确选择国家且有分配权限时，仅在该国有唯一启用且配置完整的短信通道时绑定它。未选国家则暂不分配线路。补分机使用员工选定的国家选择库存，实际电话国家只取已绑定分机。
- 新建团队员工时，页面按每行生效国家及话机授权默认勾选自动分机，允许取消。系统管理员批量创建的是团队管理员，仍需手动勾选。库存提示为打开创建窗口时的可用数量，排除已占用和有歧义的分机。Excel 预检只返回国家列表，不创建账户或预占分机。团队批量创建和导入使用 `assign_extensions=eligible`，仅为有权限的行申请分机。服务端提交时复核库存，预检不足或分机被抢占则回滚此次分配批次。其他行校验错误仍按原规则返回。手动取消时不分配分机。
- 账户与分机同事务绑定，Infinity 以话单开始时间匹配当时有效的国家、分机、员工和团队。区间包含绑定时刻，不包含解绑时刻。历史话单不回填。
- 每位员工只使用绑定的 channel_id。区号、号码校验和国家额度均取该通道国家，仍须满足团队及员工授权。未绑定、失效、缺少凭据或未授权时禁止发送，禁止回退。电话要求分机库存的唯一归属与员工当前分机号一致。历史绑定快照、历史结算及账户价格不随线路变更。
- 短信日限额只由系统管理员在「用户 → 团队管理员权限 → 服务」设置。每位员工使用团队 sms_cap 和对应国家 sms_cap_mx/co/pe/ar，未设置或 0 表示该项不限。原团队及全局短信配置、个人 sms_limit、`users.daily_limit`（停用）保留原值，不参与发送、预检和运营概览。旧接口不再允许写短信限额。
- 邮件继续使用原团队、全局及服务和个人邮件上限的最小正值。
- **适用角色**：
  - SMS：`role == 'team_member'`（自定义角色目前不在 SMS 拦截内）。
  - 邮件：`role not in ('admin','team_admin')`（team_member + 自定义角色）。
  - 成员须有有效 `team_creator_id`，否则团队限额不匹配 = 实际无限制（属配置问题）。
- **计数口径（当天已用）**：按**委内瑞拉本地日**，用 `_today_range_sql` 生成 **naive-UTC 半开区间** `[VE今日00:00, VE次日00:00)` 即 `[当日04:00 UTC, 次日04:00 UTC)`（SQLite/PG 同构），**不再**用 `date(created_at) = ve_today_expr()`（左边 UTC 日期、右边 VE 日期，20:00–23:59 VE 的记录会漏算/错算当日额度）。
  - SMS 按 `sms_attempts.quota_at` 统计每个号码的每次尝试，长短信仍占一次额度。当前预占以 `COALESCE(quota_reserved_at,created_at)` 计日。已归档拒绝保留原预占时间，旧记录缺失时依次回退至原提交时间、发送时间、创建时间。同日重试累计占用，跨日按各次占用日期分开计算。只有明确提交被拒且无消息 ID、无回执的号码可在原请求内重试，重新占用当日额度，保留原始创建时间和 `retry_history`。恢复任务仅可提交当天、同配置、带任务令牌的 `queued` 记录。提交前先持久化 `dispatching`，中断后结果未知转待核实。旧版待处理记录同样转待核实。
  - SMS 计 `status IN ('sent','pending','delivered','verifying','failed')`（**含 delivered**：已受理短信号在回执送达后不得释放当日额度；**含 verifying**：超时/结果未知同样不释放额度、防原发后重发；**含 failed**：运营商明确拒绝也是真实提交，每次实际提交（含重试期再次提交）都占用额度，防止用户反复重发失败短信无限积累计费却不消耗额度；含 simulated，因其也写 sent）；
  - 邮件按 `_today_range_sql('created_at')` 计日，计 `status IN ('sent','simulated','pending')`，退订/投诉名单地址不占额度。
- **判定**：`used + 本批数量 > limit` → HTTP **429**，整批拒绝（不会部分发送）。单批另有限制：SMS ≤ 500 号码/次，标准化后重复的号码整批拒绝。
- **并发安全（防 TOCTOU）**：多 Gunicorn worker 下，先 `SELECT id FROM users WHERE id=? FOR UPDATE` 取该账户行锁（提交时释放），再读计数，使同一账户的并发发送串行，避免两个请求同时看到"未满额"而合计超限。SQLite 通过 `BEGIN IMMEDIATE` 在读额度前获取写锁。
- **短信发送前核对**：网页发送、快捷发送、嵌入式发送均先调用 `POST /api/sms/send`，携带 `preview: true`，每批至多 500 行。此步骤不向供应商提交、不写短链、不占额度。按账户线路解析号码，显式国际区号必须与线路一致。墨西哥兼容旧 044、045、01 和 +521 写法，哥伦比亚和秘鲁检查手机号码长度和首位，阿根廷按号码库识别手机。格式检查无法证明号码已开通。
- **确认与额度**：同一标准号码只保留一项。限本人可见范围内匹配联系人，遇到同号多联系人且未明确选择时需选择具体 ID。用户可编辑后复核或明确仅提交有效行。确认框按本次拟发送的号码数判断额度，重试剔除已受理和不可重试项。确认后服务端复核账户、通道、联系人和渲染结果，仍按行锁内的实际额度判定。直接提交非法或重复号码的请求整批拒绝。
- **试算与供应商格式**：预计段数来自替换变量、短链和字符处理后的文本，预估费用只向具备费用查看权限的用户提供。实际结算继续按 `sms_attempts`。标准号码以 +CCN 表示，CC 为国家区号，N 为去掉该区号后的号码。单发和批量提交的格式由每条通道的 `sms_format` 决定，默认 `00`（00CCN），另有 `e164`（+CCN）、`digits`（CCN）、`local`（N）和 `custom`（1–12 位数字 `sms_prefix` 加 CCN）。仅在供应商明确要求时改变默认格式。历史联系人及话单不批量转换。

### Infinity 短信回执和段数核对

- 无可用通道时禁止模拟成功，模板渲染后为空时拒绝发送。字符检查使用发送人的有效线路。没有可用线路时只做本地估算。
- 手动查询先核验全部记录的账户范围，再与定时任务一样按原通道每批最多查询 100 个消息 ID。仅处理本次请求中可唯一识别且仍为 sent 的记录。缺少通道、未知状态、重复或额外返回项不得覆盖终态。
- 仅新建短信在预留时写入独立表 `sms_carrier_audit`，按记录 ID 和发送令牌区分每次提交。已纳入的短信重试另记一次，旧短信重试不纳入。原记录与重试历史均不回填。
- 仅系统管理员可按委内瑞拉预留日期、通道和国家汇总。可比范围为已受理且返回有效正整数 parts 的提交。参考差额为各次（供应商段数减平台段数）乘以预留时平台参考单价之和。拒绝、待核实和缺少有效段数分别展示，均不参与差额计算。回执改变送达状态不改变受理时的快照。
- 此表不参与额度、正式结算或历史重算。通道配置检查和应用与数据库时差检查均在本地完成。管理员主动测试通道时可利用 HTTP Date 估算时差，该值可能受代理和网络延迟影响。

---

## 10. 明细级对账口径（每一通 / 每一条 / 每一封）

> 本节定义"可逐条对账的明细流水"——每一条都由一张业务表的一行承载，无法再细分。
> 全部分组 / 汇总 / 结算都应以这些明细为唯一事实来源（`settlement`、`work-quality`、`statistics` 均由它们聚合而来）。
> **时间口径统一用"实际发生时点"**：电话取 `initiated_at`、短信/邮件取 `sent_at`；两者为空时回退 `created_at`（入队/受理时点）。**账户名一律 `JOIN users` 取 `full_name`（空则 `username`）**。

### 10.1 电话（每通一个 `voice_records` 行）

| 你要的字段 | 来源列 | 说明 |
|-----------|--------|------|
| 发起账户 | `created_by → users.username` | 谁发起的外呼 |
| 拨打对象 | `phone`（+ `contact_name` 快照） | 目标号码/对象 |
| 拨打日期及时间 | `initiated_at` | 发起时刻（空则 `created_at`） |
| 是否拨通 | `status` | `completed/answered` = 接通；`failed/no-answer/busy/canceled` = 未通 |
| 通话时长 | `duration`（秒） | 仅接通后 > 0；按分钟向上取整用于计费 |

**可补充（已存，非必需）**：`answer_at` 接通时刻、`finished_at` 结束时刻、`record_file` 是否留存录音（可作通话真实性的证据链）、`price`（供应商计费）、`extnumber` 用哪个分机呼出、`country` 归属国家。

**存储口径（2026-12 统一为 UTC/VE 双基线）**：`initiated_at`/`created_at` = 本平台发起时刻（naive UTC，与 `datetime('now')` 一致）；`answer_at`/`finished_at` = Infinity CDR 回调原始时刻经 `parse_infinity_time` 识别来源时区后**统一转 UTC 存储**（`_parse_cdr_datetime`；不再直接存原始服务器时间）；**`callback_received_at` = 平台收到（最后一次）回调的系统接收时刻**——与真实话单时间分开管理：首次回调缺 `endtime`/`answertime` 时**保持 NULL、不落接收时刻作假的结束时间**，后续完整回调经 `COALESCE(时间列, ?)` 仅回填缺失的真实时间，重复回调绝不覆盖已确认的 `answer_at`/`finished_at`/时长/挂断原因（终态幂等）。**展示一律转委内瑞拉时间**：`/api/voice/records`、`/api/voice/statistics`等返回前用 `_utc_to_ve` 把 DB naive UTC 转 `America/Caracas` naive 字符串；前端直接展示后端字符串、不二次转换。因此**主动查询（GetBill）与 CDR/状态回调两条链路最终展示出的同一通电话时间一致**。

**回调幂等与回填**：GetBill 主动查询和话单回调共用 `_voice_save_bill`。缺少、非法或负数的 `billsec`，以及无挂断原因且无有效结束时间的零秒话单，均保留原状态和时长，仅补缺失元数据。完整话单到达后，正秒数记为 completed，明确零秒按挂断原因等判定。已确认终态不重写状态和时长，元数据只补空值。只有实际收到回调才更新 `callback_received_at`。时间参数经 `_voice_db_dt` 适配 PostgreSQL datetime 或 SQLite 字符串，按 `COALESCE(时间列, ?)` 补录。

**统一匹配**：主动查询、话单回调、实时状态均调用 `_voice_find_record`。两个 UUID 指向不同记录、标识与已有值冲突、国家或分机冲突时拒绝写入。未命中的有效 customuuid 不降级。缺少 customuuid 时，可凭唯一的国家（如有）、分机、被叫号码尾 10 位与发起时间 ±15 分钟匹配未结束记录，允许首次绑定运营商 UUID。参考时间优先 starttime，其次 endtime、answertime。候选不唯一、缺少时间或分机、主动查询未拉全且没有精确匹配时均不写入。匹配和写入在同一事务内完成。

### 10.2 短信（每一条一个 `sms_records` 行）

| 你要的字段 | 来源列 | 说明 |
|-----------|--------|------|
| 发起账户 | `created_by → users.username` | 谁发送 |
| 发送对象 | `phone`（+ `contact_name`） | 目标号码 |
| 发送日期及时间 | `sent_at` | 实际发送时刻（空则 `created_at`） |
| （可选）是否送达 | `status` | `delivered`=已送达；`sent`=已受理待回执；`failed`=失败 |
| （可选）发送内容 | `content` | 正文（实际下发文本，归一化+短链缩短后） |
| （可选）内容字符数 | `len(content)` | 下发字符数（Unicode 码点），口径见 §1.5；实时计算无需存储 |

**可补充（已存）**：`billed_segments`（计费分片数）、`dr_state`/`dr_checked_at`（回执轮询状态）、`msgid`（运营商回执 ID）、`delivered_at`。

#### 10.2.1 历史无主短信与归属修复（2026-10 一次性对账）

背景：2026-09-01 至 10-08 期间，约 147,235 条真实 Rileci（`sms_api_configs` id=1，非 simulado）短信落库时 `created_by IS NULL`。成因为**账号体系建立前的平台集中批量外呼入口**（多品牌催收，api 直连），该写入路径当时不携带登录用户；**与"定时删除联系人"无关**（`run_auto_clear_contacts` 只删 `contacts`，从不写 `sms_records`；`created_by` 外键指向 `users` 而非 `contacts`）。2026-10-08 后无新增；生产库另加触发器 `trg_block_unowned_sms`（`BEFORE INSERT`，`created_by IS NULL` 即拒绝）防止复发。

第一轮归属（单次事务，已 COMMIT，`147235 = 23501 + 1296 + 122438`）：
- **A1 = 23,501**：号码在某现存账号的有主短信中出现 → 归"对该号码发送次数最多的有主账号"（同票取最小 user_id）。
- **A2 = 1,296**：无有主短信信号、但号码存在于某联系人且该 `contacts.created_by` **真实存在于 users** → 归该联系人属主（同票取最小 user_id）。
- **当时剩余 122,438 保持 `NULL`**：= 原"无任何号码/联系人信号"的集中池 111,648 + A2 中联系人属主为**已删除孤儿用户**的 10,790（40 个 id 20–176 的历史账号，无法安全还原）。
- 约束：`sms_records.created_by` 有 FK → users，A1 天然安全；`contacts.created_by` 是后加列、**无 FK**，故 A2 必须额外 `EXISTS(SELECT 1 FROM users WHERE id=contacts.created_by)` 过滤孤儿，否则触发外键错误。

第二轮：9/9 暴涨段按比例摊派（单次事务，已 COMMIT）。运营商（Rileci）侧数据显示发送量自 **2026-09-09** 起暴涨（9/8 仅 321 条/日，9/9 起 2,121+ 并逐月攀升），且业务确认暴涨段约 90% 属 AG-MX 团队（team_admin id=2）。对当时集中池中 **9/9（含）至 10/9（不含）的 118,113 条**做按比例分摊：
- **参与账号**：仅 `users.team_creator_id=2 AND is_active=TRUE` 中在该窗口有非 simulado 有主量的 **62 个成员**（6 个零量激活成员 Dana/Octavio/Lee/CEM1S2JZ017/BTQ-JZS1009 不参与）；非 AG-MX 成员（如 D-1W3004 等）一律不参与。
- **权重**：各成员在 2026-09-09～10-09 的非 simulado 有主短信条数（权重和 W=27,522）。
- **分桶方法（确定性、可复现）**：把待分摊的 118,113 条按 `id` 升序打 `row_number() rn`（1..118113），用**最大余额法（Hamilton）**按权重把总数精确切成 62 个连续闭区间 `[lo,hi]`，`rn` 落入某区间即把该记录 `created_by` 更新为对应账号。各账号目标条数 = 权重占比 × 118,113（floor 后把余数按小数部分从大到小补 1），合计精确 = 118,113，无多无少。
- **结果**：9/9 段集中池剩余 = 0；全库非 simulado 无主记录由 122,438 降到 **4,325**（= 9/9 之前的早期集中池，约 9/1–9/8，业务不归属任何现存团队，保留 `NULL`）。
- 口径性质：本轮是**基于运营商信号 + 团队实测量的估算性归属**，不是号码/联系人证据归属；分摊仅影响坐席/团队维度的工作量与费用归集，品牌（业务线/APP）维度不变。审计时可凭同一权重表与 `rn` 分桶完全复现。

**集中池品牌对账（只读，不改 sms_records）**：库内视图 `v_sms_brand_tag` 对全部非 simulado 短信按 `content` 关键词打品牌标签（36 品牌 + `Generico` 泛催收模板；按优先级取唯一品牌，长词/精确词优先，`COMPA` 用 `app compa` 避免西语 compañía 误匹配）。列：`id, phone, created_by, billed_segments, status, created_at, brand, is_pool`，其中 `is_pool = (created_by IS NULL AND api_msg NOT LIKE '%simulado%')`（两轮归属后 = **4,325**）。与运营商按品牌对账用 `sum(billed_segments) × 单价`，不要用条数；品牌只对应业务线（APP），**不等同于 AG-MX/AK-MX 等坐席团队**，故不能据此做团队归属。视图可 `DROP VIEW` 随时移除。

**9 月对账视图（只读，供 Rileci 按天/账号对账，不改 sms_records）**：库内 3 个视图，仅 `SELECT` 聚合、零写入，可 `DROP VIEW` 移除：
- `v_sms_sep_summary`：9 月总账一行 = `{filas, segmentos, telefonos, sin_dueno, seg_sin_dueno}`（全月计费段 98,232，剩余无主 4,325 / 7,077 段）。
- `v_sms_sep_daily`：9 月每天汇总 = `{dia, filas, segmentos, con_dueno, sin_dueno, telefonos}`。
- `v_sms_sep_daily_account`：9 月每天×账号归属明细 = `{dia, cuenta, user_id, filas, segmentos, telefonos}`（`created_by IS NOT NULL`；**不含**无主剩余，取对账总账按"全月总量 − 此明细"即得无主部分）。导出 CSV 用 `\copy (SELECT ... ) TO STDOUT WITH CSV HEADER`。9 月口径：`93,144 = 已归属 88,819 + 早期无主 4,325`。

### 10.3 邮件（每封一个 `email_records` 行）

| 你要的字段 | 来源列 | 说明 |
|-----------|--------|------|
| 发起账户 | `created_by → users.username` | 谁发送 |
| 发送对象 | `recipient_email`（+ `contact_name`） | 收件邮箱 |
| 发送日期及时间 | `sent_at` | 实际发送时刻（空则 `created_at`） |
| 是否有回复 | `email_replies` 关联 | `LEFT JOIN(email_replies ON original_record_id=email_records.id)`；存在行即有回复，`is_read` 标记是否已读（见下） |

**回复口径（重要）**：
- "有回复"= 该封邮件的 `email_records.id` 能在 `email_replies.original_record_id` 找到对应行。
- 回复的**关联规则**：按自动回信关联（SNS 回调经 From/To 匹配原始外发记录）或人工在回复详情页把回复挂到某封外发记录（`POST /api/email/replies/<id>/contact` 与 `original_record_id`）。未配置 SES 收发规则时，回复不会自动进入系统 → "是否有回复"为空是**接收链路未配置**而非无回复。
- 一封信可对应多条回复；若要"是否至少一条"用 `EXISTS`。

### 10.4 端到端对账单（建议的审计视角）

| 维度 | 电话 | 短信 | 邮件 |
|------|------|------|------|
| 发起账户（员工） | ✅ | ✅ | ✅ |
| 发起账户所属团队 | employees.team_creator_id（admin 全量） | 同左 | 同左 |
| 对象 | phone | phone | recipient_email |
| 时点 | initiated_at | sent_at | sent_at |
| 结果 | status + duration | status | status + 有回复？ |
| 成本 | price(completed) | billed_segments×单价 | 1 封×单价(sent) |

### 10.5 统一活动流水（可用的现成实现）

平台已提供 `GET /api/activity` 与前端 `#/activity`（Actividad Consolidado），把电话/短信/邮件**混排成明细流**，每行即 10.1–10.3 的一条行为，并额外注入：

- `kind`：`phone` | `sms` | `email`
- `at`：统一时点（电话用归档 `started_at`，短信和邮件用 `sent_at`，空则 `created_at`。列表返回 UTC，前端转 VE 一次，CSV 直接输出 VE）
- `account` + `team_name`：发起账户姓名 + 所属团队（团队负责人归入自己的团队，成员按 `users.team_creator_id` 归属，无团队显示 "Sin equipo"）。选定团队后，账户下拉只列出可见的本团队启用账户，切换团队重置账户与页码。列表和 CSV 对团队、账户取交集。
- 电话：只取现用 Infinity 来源同步区间内的 matched 归档，必须有员工、团队 ID 和名称。使用通话开始时的员工、团队快照和归档 answered、seconds、country。按 source + call_key 唯一，不叠加本地拨号、不联网补录。团队筛选同时约束可见账户和快照团队，未匹配不进入综合活动。此变更不影响正式结算。
- 邮件：`reply_count`（该邮件收到的回复条数，0=无回复，`null`=该类无此维度字段）

筛选支持：`kind`、`date_from/date_to`、`team`（按团队单元=负责人+成员）、`account`（单个账户）、`search`（目标/联系人/内容/状态）、分页；`?export=1` 输出 UTF-8-BOM CSV（Tipo, Fecha y hora, Cuenta, Equipo, Destino, Contacto, Resultado, Duracion(s), Con respuesta），导出上限 100000 条（`_activity_cap()`）。按时间降序，同一时刻电话、短信、邮件依次排序，短信按 ID 和重试序号降序，电话按来源和归档键升序。

内容搜索和团队邮件与综合活动共用团队及账户交集规则。空筛选保留登录账户原有范围，非法编号、越权或不相交的筛选返回零条。个人记录始终限本人。短信和邮件记录按委内瑞拉日历日筛选创建时间，搜索包含发送账户用户名；记录数及 CSV 使用相同条件，按创建时间、记录 ID、短信重试序号降序。CSV 忽略页码和每页条数，受 `SMS_EXPORT_MAX_ROWS` 限制。团队邮件导出仅供拥有该页面和导出权限的管理员使用，不含正文与费用。

**作用域**：与 SMS/邮件一致（admin 全量 / team_admin 自己+成员 / member 仅自己）。前端页面当前仅 admin 可见菜单；接口本身按登录角色收敛，后续如需开放给团队管理员可放开菜单即可。

| 列 | 来源 | 说明 |
|----|------|------|
| Tipo | `kind` | phone/sms/email |
| Fecha y hora | `at` | 三渠道统一时点 |
| Cuenta | `users.full_name`(=username) | from `created_by` |
| Equipo | `team_name` | 团队负责人名（`team_creator_id`） |
| Destino | `phone` / `recipient_email` | 拨打对象/收件邮箱 |
| Contacto | `contact_name` | 名称快照 |
| Resultado | `status` + `answered`/`reply_count` | 是否拨通、邮件是否有回复 |
| Duracion(s) | `duration` | 电话通话秒数 |

### 10.6 基于明细数据的员工工作监控（建议方向）

明细流水是员工监控的**数据底座**（可逐条追查"谁、何时、对谁做了什么"）。围绕 10.1–10.5，建议的监控口径：

1. **工作量**：按账户对 `kind` 计数（电话/短信/邮件各自多少条）——直接复用 `/api/activity` 的 `count(kind)`，配合 `at` 做时间窗口/按时段。
2. **质量**：
   - 电话拨通率 = `answered=1` / 电话总数；
   - 电话平均通话时长 = `AVG(duration_sec)`（空话/秒挂 = 低质量信号）；
   - 邮件回复率 = `reply_count>0` / 已发送邮件数；
   - 短信送达率 = `status=delivered`（需已接运营商回执）。
3. **时效/承诺**：与已实现的 `/api/admin/work-quality`（Calidad del Trabajo）配套——它聚合各联系人"最近触达"并与承诺跟进时间对比，判断员工是否按承诺及时跟进、是否有停滞/逾期。明细流为它提供"最近触达"的逐条证据来源。
4. **空转/低效**：单一账户在窗口内有大量 `initiated_at`/`sent_at` 但 `status` 多为 failed/未拨通 时，提示进运营商或号码质量问题而非员工效率问题——建议先排除客观失败再定性；这是判定"偷懒"前的**排除口径**。

**约束**：① 判定"偷懒/怠工"需以客观动作（明细行）+ 承诺对比（work-quality）双证据，避免单一指标误伤；② 数据可信度依赖回调/回执链路接通（电话 CDR、短信回执、SES 收发）——监控上线前应先确认这三条链路在目标部署已接通（见 10.3 回复口径提示）。

---

## 11. 使用这份规范（给 AI 的约定）

1. **少用分组、多用明细**：任何"按账户/按团队发了多少"的结论，最终都要能反向落到 10.1–10.3 的具体行为上（可追查、可对账）。
2. 回答任何"发了多少/成本多少/送达率多少"前，**先明确角色作用域**（这是可见范围前提）。
3. SMS 对账/送达率口径 = **送达/受理**（排除 in_flight 与 simulado）；不要混淆"发送总数"与"送达数"。
4. 短信按实际提交次数和分段计费，邮件按已发送封数计费，Infinity 按接通话单价格结算。
5. 需要"和运营商日报一致"时，务必用默认 `report_tz=carrier`（UTC+8）。
6. 联系人维度统计一律 180 天窗口 + 尾10位/小写邮箱匹配。
7. 数据出现矛盾时：以本文件定义核对代码，更新文档而非猜测数字。

---

## 12. Infinity 固定回归基准（169 条话单，2026-12 实测数据）

> 正式验收固定基准：同一时间范围的真实 Infinity 原始话单，页面/统计/导出数量必须与此完全一致。

### 12.1 原始数据（实测 2026-12，VE 时区展示）
| 分机号码 | 呼叫总数 | 已接通 | 未接通 | 接通率 | 总时长（秒） |
|---------|---------|-------|-------|--------|------------|
| 3640711001 | 30 | 23 | 7 | 76.67% | 135 |
| 3640711002 | 29 | 23 | 6 | 79.31% | 75 |
| 3640711005 | 17 | 13 | 4 | 76.47% | 40 |
| 3640711006 | 53 | 36 | 17 | 67.92% | 261 |
| 3640711011 | 40 | 22 | 18 | 55.00% | 184 |
| **合计** | **169** | **117** | **52** | **69.23%** | **695** |

### 12.2 基准验收等式（必须全部成立）
- 呼叫总数 = 已接通 + 未接通（每分机 + 全局）。
- 每个分机统计行数 = 该分机详情（`#/voice-cdr`）实际返回行数。
- 所有分机呼叫数之和 = 同范围话单总数 = 同条件 CSV 导出数。
- 通话总时长 = 对应话单 `billsec` 之和。
- 页面查询数量 = 相同条件 CSV 导出数量；同一记录不得重复计入统计。
- 接通判定全链路统一：**`answertime` 非空 = 已接通**（Infinity 对账口径；本地 `status=completed` 属本地终态口径，属不同口径，页面须标注）。

### 12.3 时区回归基准（2026-12，北京时间 → 委内瑞拉时间）
| Infinity 北京时间 | 平台委内瑞拉时间 |
|------------------|-----------------|
| 2026-12-14 11:59:59 | 2026-12-13 23:59:59 |
| 2026-12-14 12:00:00 | 2026-12-14 00:00:00 |
| 2026-12-15 11:59:59 | 2026-12-14 23:59:59 |
| 2026-12-15 12:00:00 | 2026-12-15 00:00:00 |

- 数据库统一存 UTC；前端统一显示委内瑞拉时间；浏览器切换时区不影响显示。
- 跨午夜通话按呼叫开始日期归属（`starttime` → VE 日）。
- 回调、主动查询、页面展示、CSV 导出时间一致。

### 账户业务授权与结算

- 未建立 `business_access` 的账户沿用原通道和邮件限额。短信仅使用所属团队的服务限额，团队未配置时无短信日限。旧版 Accesos 国家清单仅作参考，系统管理员保存团队服务后启用国家范围。话机、短信分别校验。团队的分配权限控制管理操作，服务范围控制员工实际使用。
- `business_access` 的通道国家只用于业务路由，保留账户国家、团队、原短信结算口径及历史记录。按委内瑞拉自然日，短信按第 9 节的团队服务配置计算，邮件沿用原限额规则。0 表示该项不设限。
- 菜单单独保存，`explicit_menu` 标记新保存的菜单，未保存的账户沿用原自动授予逻辑。Data Agent 只读报告按当前有效的同团队员工和具体数据类型授权。权限变更写入 `access_history`。
- Data Agent 的 `/api/agent/report?member=all&kind=…` 默认按委内瑞拉当天汇总，每名已授权员工显示对应明细行数（含零），总数为各行之和。短信按尝试行计数，包含重试，不能用作计费段数。汇总不提供录音或导出。单人导出需团队允许、该员工导出权限及对应报告权限。

### 短信分国家日限额

- 团队服务显示已启用线路的每日上限（国家和共享限额取最小正值）。新增不限量线路须再次确认具体国家，后台按原配置与新配置的差集校验。一次性恢复脚本只设置 AK-AGR 的 ar=30 和 PACHUCA-MX 的 mx=100，权限历史 actor_id=0 标识系统脚本，不重置已用额度。

- 团队服务的 `sms_cap_mx/co/pe/ar` 分别限制每位员工在对应短信通道国家的当日尝试次数。未设置或为 0 时不额外限制。团队服务的跨国总限额统计所有国家，实际可发量取两种剩余额度中较小值。关闭 SMS 勾选才是禁用。降额后保留实际已用量，短信接口剩余额度下限为 0，无限额时返回 null。
- 以委内瑞拉自然日计算，按每个号码每次提交计一次。预占时写入 `sms_records.quota_country`，重试保留原尝试国家。旧记录按原通道配置识别，无法识别的当日尝试计入每个受限国家，总计只计一次。历史结算不变。

### 管理员分级授权与国家路由

- 系统管理员在 Gestión 中分别控制成员创建、Data Agent 创建、账号管理、数据授权及各渠道分配。关闭数据授权会阻止团队管理员变更授权，已有查看范围继续有效。撤回某位员工的查看权限需在 Datos 中取消对应项。团队管理员不能创建其他自定义角色。
- 系统管理员可为团队管理员指定个人短信通道 manager_channel_id，仅限已授权的国家。该通道不会分配给成员。管理权限与个人线路独立。旧自定义角色未配置线路时也不能使用团队默认国家发送。
- 团队管理员仅可批量重置本团队普通员工密码。邮件发件映射的新增、编辑、删除和批量导入受邮件分配权限约束。

### 区号与模板验收

- 新建或导入的本地联系人号码默认采用当前短信路由国家，语音直拨本地号码采用当前电话路由国家。带 + 或 00 的国际号码保留国际区号，历史联系人不批量改写。国家额度仍按实际使用的短信路由统计。
- 新版员工页面发送短信或发起通话时附带打开页面时的路由国家。服务端发现国家变化返回 409，要求刷新后复核收件人。旧客户端未传该字段时仍执行实时权限校验。
- 模板按本次规范化号码及联系人可见范围取值。短信额度与结算相互独立，切换路由不会改写员工所属团队或结算国家。

### 系统管理员运营核查

- Usuarios → Control operativo 提供当前团队普通员工的分机、电话和短信国家、短信通道与日限概览，复用原 Permisos 编辑入口。列表不含归档员工。短信每日总上限与国家上限都读取所属团队服务设置。显示配置，不代表运营商已注册或在线。
- 权限审计取自 access_history，按委内瑞拉日期、操作者、受影响账户或团队用户名筛选。只覆盖已写入该表的变更，不回填历史。
- 通道监控按委内瑞拉日期查询 sms_attempts、voice_records、email_records 的 created_at，区分 failed 与未结束状态，不含 simulated 和 suppressed 状态。存在失败即提示复核。短信国家按 quota_country，电话按本地记录 country，空值单列。此表按页面查询刷新，不探测供应商，不对外发送通知。
- Liquidación 国家汇总按账户当前 country 分组，汇总已有的账户结算金额（先按账户舍入再相加），无国家和未分配短信分列。路由国家不改变结算国家。原按团队、账户及平台合计的口径保持不变。
- 结算页按委内瑞拉日期筛选，倒序或无效日期返回 400。内部对账分别比较短信、电话、旧话机、邮件和总额，以分为单位核对。团队表另列不属于有效结算团队的账户，以及 created_by 为空的未分配短信。账户明细加上未分配池后与平台核对。归档账户仍参与费用计算。对账一致只说明内部汇总一致，不能证明单价有效、记录完整或供应商账单一致。
- 团队与账户结算表都列出 completed 通话和 sent 邮件数量，动作表继续展示所有状态的通话和邮件。无法关联账户的已接通电话和已发邮件只提示数量。邮件暂停状态和零单价分别提示，按 4.2 的发送单价或固定参考价计价，不推算历史价格。
- 渠道监控还排除 api_msg 含 simulado 的短信。失败率为 failed 条数除以筛选期内该渠道及路由的有效记录数。电话 busy、no-answer、canceled 单列。最早未结束时间取期内 initiated、pending、verifying、ringing、answered 的最小创建时间，转委内瑞拉时间。
- 系统管理员可在 Control operativo 对同一启用团队的 1 至 500 名启用普通成员批量设置单项业务开关或邮件附加日限。0 仅移除对应附加限制。保存前复核版本及账户，启用电话要求已有该国分机绑定，启用短信要求有效通道。失败整批不写入。只记录实际变更，不更换国家、团队、分机、短信通道或全局邮件状态。
- Data Agent 报表的“今天”和返回汇总沿用原授权和委内瑞拉自然日，明细每页 50 条。导出仍需对应授权。

### Infinity 话单归档与员工归属

- 系统管理员在 Usuarios → Control operativo → Infinity · Historial CDR 查看独立归档。按呼叫开始的委内瑞拉自然日筛选，可搜索团队、员工、国家或分机。匹配数只计有明确员工归属的行。接通和时长沿用第 12 节。页面不返回原始 JSON、电话号码或录音链接。
- 单独的 sms-infinity.timer 在手动安装后每次任务结束约 5 分钟再次运行。只调用启用且配置完整的 Infinity GetBill。首次从委内瑞拉当天零点起，结束留两分钟，后续重查最近两小时，长时间中断时每轮每来源向前补最多 12 小时。超过重查窗口才出现的话单有可能遗漏。进度按国家、域名和应用 ID 隔离。截断、批内重复键、无效时间等拒绝整窗，其他来源独立提交。
- 员工综合报表、呼叫记录、通话统计、分机话务统计查询包含委内瑞拉今天时，有话单权限的页面请求可触发后台归档。单个 Compose 应用容器内，Web 进程与定时任务通过文件锁共用一个任务，结束后 60 秒复用状态。自动刷新默认关闭，可选 1 或 5 分钟。同步中页面继续展示已归档数据并按原权限复查，查询时间和同步尝试时间均不能代替各国覆盖截止时间。导出、历史日期查询与普通只读审计不触发归档，归档起点前的既有 GetBill 查询保持原逻辑。
- infinity_cdr 只追加首份原始话单。优先按 uuid 去重，缺失时采用开始 UTC、分机、customuuid、主被叫号码、方向和方式的组合。重复同步保留首次内容，不自动追改运营商更正。同步不回写历史 voice_records，不纳入结算。
- infinity_bindings 在首次同步、应用内账户与分机配置事务提交时及每轮同步前检查，有变化才新增快照。只匹配通话开始时已观察到的唯一在职普通成员、有效团队和同国家分机池的明确一致绑定。无快照为 unknown，冲突或缺少双向确认标为 conflict，空闲为 unassigned。先前历史不按当前绑定反推。绕过应用直接改库的换绑无法可靠追溯，需人工复核。

### Infinity 拨号证据只读核查

scripts/audit_infinity_evidence.sql 按全量归档统计，每条话单只归入一种结果。以同类型 customuuid 或 uuid 对照 voice_records 的 customuuid 或 provider_uuid，排除空值和占位符，排除重复、标识冲突、国家或分机不一致。拨号记录发起时间与话单开始时间相差超过 120 秒转人工核查，此阈值仅用于筛查。员工需在通话时已创建、未归档且当前角色为普通成员。first_map_only 仅为首次快照对早期话单的提示，不能证明历史归属。candidate 是待复核的拨号人，corroborated 表示拨号人与快照一致，均不推断历史团队。country_reason_total 和 archive_total 为重复展示的合计，不跨行累加。查询不回写、不计费。

scripts/audit_infinity_origin.sql 按归档原始 callmethod 汇总呼叫方式，另按已同步时间窗统计本地 Infinity 拨号尝试。两组数据不能相加。辅助核对使用同国家、同分机、去除非数字后完整被叫号码一致（至少七位）、发起时间相差不超过 120 秒，检查双向唯一性。review_only 仅表示存在可人工复核的线索，未排除唯一标识冲突，不据此补录员工或团队，不切换报表或计费。

### Infinity 团队通话核对（只读）

系统管理员在 Liquidación 的 Infinity · Consumo por equipo 查看试算基数。每个启用的 Infinity 来源按当前国家、域名和 AppID 选择，按委内瑞拉日期与归档已同步区间取交集。起点包含、终点不含，区分覆盖完整、覆盖部分、未同步和范围外。使用通话时的团队 ID 和名称分组，matched 组按员工 ID 去重。无历史快照、未分配、冲突单列，归属字段缺失不计入团队。接通使用归档 answered，通话秒数合计按 seconds 汇总，另列接通秒数和接通零秒数。没有合同价格时不计价，不叠加至原 voice_records、旧话机及平台结算。

同一国家和日期段可对照管理员呼叫记录分页、通话统计和分机话务统计。按分机、绑定状态、员工和团队核对次数、接通和秒数，再核对团队预览。不同同步截止时间或截断时不能得出一致结论。覆盖部分的比较仅代表已同步区间。

角色菜单页对所有角色和新建角色提供相同的 30 个侧栏选项。首次保存前沿用原菜单。菜单偏好保存于 system_settings 的 sidebar.role.<角色>，普通角色仍同步原可授权页面。已有个人菜单优先。受限项勾选后以禁用链接显示。管理员隐藏菜单仍可通过 #/role-permissions 管理。Data Agent 的专属只读报告常驻。角色菜单不授予管理员身份、国家、通道、额度或额外员工数据范围。查看页面不写入设置。

### Infinity 电话合同试算（USD，不入账）

仅用于管理员结算页的估算。对选定 VE 时段内已归档且 answered=1、seconds>0 的每通电话计算。阿根廷 0.18 USD/分钟，1+1 秒；秘鲁 0.009 USD/分钟，按秒；哥伦比亚仅 direction=2 外呼，0.01 USD/分钟，按秒，呼入和缺少有效方向的正时长接通话单单列；墨西哥 0.05 USD/分钟，每通向上取整到分钟。其余三国暂不区分方向。未接通、接通零秒暂不收费。按团队或未匹配状态汇总计费秒数，乘每分钟费率后除以 60，用 Decimal 四舍五入到 6 位；国家合计独立计算。试算按本组费率重放所选归档，未设置合同生效日期。缺少同步覆盖不代表零费用。只读展示，不写入历史话单、账户余额或正式结算。

跨国家试算按通话时的团队 ID 合并，保留归档名称。未能确认团队的记录单独汇总。每组及总计以各国计费秒数乘 USD 分钟价之和除 60，独立四舍五入到 6 位，不累加已舍入金额。仅汇总有费率且与已同步时段相交的归档数据，缺口和方向未定价项单列。三个报表对比按明细逐通重新计算计费秒数，并以整数微美元核对各组及国家试算金额。

管理员结算页可按国家、通话时的团队及员工 ID 展开 Infinity 试算明细，显示归档账号名称与分机。只读取已匹配的快照，员工调岗或分机换人后不追溯调整。未确认归属的费用只进入平台试算。三报表核对增加按团队和员工 ID 对比呼叫数、接通数、时长、计费秒数及试算美元金额。

综合试算（USD）按原结算的短信、邮件、旧话机金额加 Infinity 估算，排除原 voice_records 费用以免重复。团队按 ID 关联，保留独立账户、未分配短信及未分配语音的独立行。平台独立计算，展示平台与各行之和的舍入差。缺少全部可定价话单时不显示综合试算，覆盖不完整时显示提示。原正式结算、历史记录及邮件开关不变。

管理员结算页的综合试算明细可按国家、团队和账户联合筛选，CSV 使用同一份已加载快照及 VE 查询日期，包含筛选合计。短信、邮件和旧话机费用按结算账户国家及结算团队归集，Infinity 费用按通话国家和已归档团队、员工 ID 归集。不同国家或团队分行，未分配短信归入无国家，未匹配电话仅按国家列入未分配。金额按筛选范围汇总后独立舍入至 6 位，显示行金额之和可能有尾差。无可定价话单时综合费用留空标记。覆盖不足时页面及 CSV 显示提示。仅综合试算明细及其导出使用这三个筛选条件，正式账单和其他报表不受影响。

### 团队管理员只读结算

系统管理员在 Usuarios → Permisos → Gestión 为每个团队管理员单独开启“Consultar liquidación del equipo”。缺省关闭，需同时允许“Ver costos del equipo”。关闭成本权限会撤销结算许可，之后须单独重新授权。团队结算入口随有效业务授权显示，独立于角色和个人菜单。策略归属必须与当前团队管理员 ID 一致。团队查询仅接受日期参数。导出还需具备 Exportar datos 权限（沿用未配置时允许的规则），下载前通过 /api/team/settlement/export-check 复核登录身份、团队及授权。CSV 取本团队已加载的试算明细，沿用当前筛选和合计。管理员全平台接口保持独立。

本团队的短信、邮件、本地电话及旧话机与系统结算中的团队行使用相同口径，计入团队管理员本人和当前归属该团队的员工（含归档）。Infinity 试算仅取通话时团队 ID 一致且已匹配、员工与团队快照完整的归档。无匹配不推断、不回填。平台未分配费用、其他团队、全局对账及操作统计不返回给团队。撤销授权后后续请求拒绝访问。

### Data Agent 短信和邮件记录

Usuarios → Permisos → Datos 按在职同团队员工勾选授权。SMS 统计 sms_attempts 的尝试行（含重试），Correos 统计 email_records 的记录行，均按 created_by 和各自 created_at 的委内瑞拉自然日筛选，默认当天。记录量包含各状态，不代表计费量。无主记录不展示。
勾选员工即同时开启短信和邮件（含明细）、本地通话和录音，团队允许导出时同时授权报表导出。原有部分授权保持不变，除非显式选择或取消该员工。取消勾选并保存会撤销该员工的访问权限。新增联系人报表已停用，历史授权不再生效。只读页面分别增加号码及短信正文、收件邮箱及主题和邮件正文，按纯文本展示。既有 CSV 授权不包含这些字段。角色菜单仅控制快捷入口，不能授予记录访问权限。撤销授权后下次查询生效。

### Data Agent 的 Infinity 话务范围和日对账

三个话务报表复用员工 read_voice 授权，按当前有效同团队员工 ID 与通话时已匹配的团队、员工快照同时过滤。只查归档同步覆盖区间，不按当前分机推断，不回退实时 GetBill。无主、冲突、快照不完整的记录不展示。本地通话报告单独保留。录音按话单键重新检查 read_audio，导出要求团队许可和选中员工全部具备 read_export。没有授予任何费用权限。

运行模式下 python -B app.py audit-infinity [YYYY-MM-DD] 以委内瑞拉当天为默认日期，启动后台任务之前执行 PostgreSQL 只读快照核查并退出。按当前有效来源校验话单快照、原始 billsec、应答、逐通话计费秒数，核对员工汇总、各渠道结算差额与综合试算。按 ID 输出 Data Agent 可见话单数，不输出号码或正文。部分同步及缺少费率单列，试算不写入账单。

### 当前路由与限额验收

audit-routes 仅在 PostgreSQL runtime 只读快照运行，要求邮件暂停。按启用团队输出配置的国家列表和分国家每人上限，按团队、国家、短信通道、电话配置和最新绑定快照汇总在职员工。单列无团队员工、失效归属及需要核查的分机。短信限额核对实际 member_sms_quota 与管理页配置的上限，剩余额度仅表示额度余量，不保证通道可用。国家限额为 0 时不单列该国使用量。电话 configured 仅代表本地配置和分机校验通过，不表示运营商在线或已授权 GetBill。此命令不访问供应商。

### Infinity 各国同步状态

管理员 Historial CDR 和 audit-infinity 按启用且配置完整的当前来源检查同步进度，独立于报表日期、话单量和旧来源。无进度或起止相同为未同步，截止时间早于起点或晚于当前 UTC 为时间异常。截止距现在满 25 分钟标记滞后，保留原有告警阈值，容许多次 5 分钟轮询及 2 分钟安全延迟。状态仅反映覆盖进度，不证明最近一轮任务成功或整天数据齐全。

### 员工综合报表（agent-report）

系统管理员可查看启用团队的全部在职启用成员，可按团队筛选。团队管理员需获得角色或个人菜单授权，个人配置优先，仅限本人团队。管理员面板只提供活动汇总和有权导出的 Excel，不授予消息、录音或费用明细。员工归属按当前团队，通话另须同时匹配通话开始时的员工及团队。普通员工和自定义角色无此接口权限。Data Agent 角色可关闭综合报表，原有员工授权保留，独立话单权限不变。


Data Agent 使用专属首页 Resumen de agentes 和有话务授权时的呼叫记录入口。角色菜单选择不会扩大已分配的数据范围。按当前有效授权分别展示员工的 SMS 尝试、邮件记录及通话开始时归属该员工及当前团队的 Infinity 归档。账户国家筛选按员工国家，跨国通话按实际线路汇总。日期使用 VE 自然日，保留零活动员工，无该渠道授权显示横线。SMS 成功含 sent 和 delivered，邮件成功为 sent，失败仅 failed，其他状态只计总数。通话秒数合计取 seconds，平均时长取接通秒数除以接通次数，超过 30 秒仅计接通话单。分机及首末通话取查询期间归档。去重呼叫按线路国家和目的号码，短信按号码。Excel 仅含有权导出的选中员工活动汇总，按请求重新核验团队与个人导出权限。无费用、单价或结算字段。

### 筛选、汇总和导出的一致性

- 用户列表与普通 Excel 导出共用当前管理范围、角色、用户名或姓名条件，排除本人和归档账户。批量密码导出仍按原操作指定的 ID 处理。
- 使用量日统计按请求的委内瑞拉自然日范围统计短信尝试。未传日期参数时保留最近 30 天，显式传入两个空日期表示全部日期。超过 3660 天跨度时只列有记录的日期。工作质量页的可选团队独立于筛选后的统计结果。
- 团队共享群组只统计调用者可见的联系人。短信和邮件选择器仅查询收件人字段，不受明细分页截断。邮件回复中的原邮件和联系人各自按当前权限匹配。
- 员工综合报表按团队、国家、关键词筛选成员选项。全选与取消只影响这些候选成员。呼叫记录、通话统计、全部团队和用户目录的下载使用最近成功查询的条件，下载时重新取数，期间新增的记录可能导致数量变化。

### 应用发件地址归属
团队映射以团队 ID 和去首尾空格、转小写后的应用名唯一标识，系统默认项单独去重。一次性复制仅新增目标团队缺失的私有映射，保留来源启停状态及目标已有项。两边后续独立维护。新待发邮件入队时保存发件人显示名，历史记录不回填。

### 联系人快速录入
- 联系人 → 快速录入支持逐行带字段名的详情，以及用制表符分列的列表。无表头时依次为姓名、电话、APP、金额、优惠金额、邮箱、付款链接、备注。可省略尾列，保留中间空列。最多 200 行。原文由浏览器解析，不上传未映射的列。
- 预览不写库。确认时重新检查号码、群组权限及 APP 可用范围，整批通过后只新增当前账户的联系人。对当前账户按规范化电话与大小写不敏感的 APP 检查重复，允许同号不同 APP。APP 为空时使用用户指定的本批默认值，未指定则保持为空。群组仅使用本批选择。
- 本地电话依据当前短信路由规范化，明确的国际前缀按号码所属的已支持国家校验，不授予发送权限。金额支持 1234.50、1234,50、1,234.50 和 1.234,50。存在歧义的 1,234 等格式需人工确认并改写。未识别的字段不推断。不会自动触发短信、邮件、分案或费用计算。
