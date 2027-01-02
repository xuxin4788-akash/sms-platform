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
| `hr_recruiter`、`trainer` | 人事仅入职工作台；获权培训员可共享本队培训池的监控、改密及在训绑号权限 | 人事按永久归属，培训按本队在审阶段或本人经手的本队档案查看审核反馈 |
| 自定义角色 | 等同 member，除非勾选了团队级菜单权限（由 `role_permissions` 驱动） | 同上 |

> 角色解析唯一入口：`get_me` 读 `role_permissions`。`team` 过滤（按 team_admin）与 `sender` 过滤（按单账号）都会通过 `_resolve_team_scope_filter` 收敛到当前角色可见范围——超出即被钳制。

---

## 1. SMS（短信）

### 1.1 核心对账口径（`/api/sms/statistics` + "Conciliacion con operador"）
首页的 `total_contacts` 和 `total_promises` 每次实时查询，即使命中短信统计缓存也重新校验范围。管理员可查全部，团队管理员查本人及本队非个人门户账号，其他账号仅查本人。指定 `user_id` 时只统计授权范围内选定账号。两项不受短信日期筛选影响，承诺按员工综合报表的当前联系人口径统计。

对账视图**只统计真实到达运营商的记录**，用 `api_msg` 排除模拟发送（`NOT LIKE '%simulado%'`）。

| 指标 | 口径（逐行判定） |
|------|-----------------|
| `submitted`（已提交/受理） | `api_code = 0` **且 `status NOT IN ('pending','verifying')`**（运营商明确受理；未提交/结果未知不虚增） |
| `delivered`（已送达） | `status = 'delivered'`（最终状态 DR=1） |
| `in_flight`（发送中） | `status = 'sent'`（已受理，DR 未回执） |
| `rejected`（被拒） | `status='failed' AND api_code > 0`（提交时被拒；`NULL` 自动排除） |
| `failed`（失败） | `status = 'failed'`（包括提交拒绝和受理后送达失败） |
| `pending`（待发送） | `status = 'pending'`（已入队或提交中，尚未持久化结果；单独展示） |
| `verifying`（待核实） | `status = 'verifying'`（结果未知：超时/连接异常/运营商漏回号码/无 msgid；**响应超时占额度，禁自动重发**；单独展示） |
| `simulated`（模拟） | `api_msg` 含 `simulado` |
| `total` | 该范围内所有真实记录（排除 simulate） |
| `delivery_rate`（送达率） | `delivered / submitted`，即**累计已送达 / 累计已受理**（不含 in_flight，因为尚未回执） |
| `billing_parts` | `SUM(billed_segments)`（按 `sms_attempts` 中每次实际提交的分片数求和，含业务拒绝、提交后响应超时和有效重发，不含新接口异常） |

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
- **计费依据**：新预占写入 chargeable=0，提交结果确定后冻结 1 或 0，重试将判定随旧尝试归档。sms_attempts 和 sms_billed_attempts 共用该判定。受理后送达失败、运营商业务拒绝（黑名单、内容、单号频控等）及提交后响应超时（-2，verifying）均计费。回执只改变送达状态。一次提交最多计一次。
- **接口异常**：请求级 101/102/103/104/105/106/109/110/120、号码级 105/109/120、未建立连接、异常响应、无有效受理凭据且不属于明确拒绝或响应超时、通道保护拦截均不计费。号码级 106 是模板拒绝，计费。请求级 102/103/104/106/110 暂停该通道 300 秒，其他上述请求错误及连接失败、异常响应暂停 30 秒。已发出的请求正常处理。待核实禁止自动重发。
- **历史兼容**：chargeable 为空的旧记录和旧归档不回填，按原有 sent、delivered、failed、verifying 且 api_code=-2 规则计费，排除原有模拟及未配置情况。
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

SES 反馈单独记录在 `email_feedback_events`，按 SES 消息、地址和事件类型区分最终结果。SMTP 接受不等于收件箱送达。异步退信和投诉不改写已提交记录和计费。未关联事件禁止按地址猜测历史记录。禁发原因、授权和提交检查见 [SES 上线检查](deploy/SES-GUARD.md)。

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
| SMS | 国家价 > 国家 api 配置 > 全局默认 | `SUM(sms_attempts.billed_segments)` | 每号码每次实际提交，含业务拒绝、提交后响应超时及计费重试 |
| 邮件 | 发送时的全局单价，旧记录按固定参考价 | 1 封 = 1 单位 | 仅 `sent` |
| Infinity | 运营商话单 price | 每通 | completed |
| 历史费用 | 见第 3 节 | 按账号汇总 | 只读 |

- 短信按**国家**分开配置与计价；邮件按发送时的**全局单价**计价（`#/email-pricing` 为统一计费页）。
- 所有只读统计必须用列名（PG RealDictCursor），禁止整数索引。

---

## 8. 工作质检 / 流程质检（`/api/admin/work-quality`）

admin 可按团队筛选。team_admin 默认获得 work-quality，旧个人菜单按角色补齐，显式个人菜单优先。移除授权后拒绝访问。团队管理员请求一律锁定本人团队，忽略传入的 team，员工、联系人、队长、活动明细和汇总均按本队查询，前端隐藏团队选择。其他角色无权访问。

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
  - SMS 按 `sms_attempts.quota_at` 统计每个号码的每次尝试，长短信仍占一次额度。当前预占以 `COALESCE(quota_reserved_at,created_at)` 计日。已归档拒绝保留原预占时间，旧记录缺失时依次回退至原提交时间、发送时间、创建时间。同日重试累计占用，跨日按各次占用日期分开计算。只有明确提交被拒或通道保护拦截且无消息 ID、无回执的号码可在原请求内重试，重新占用当日额度，保留原始创建时间和 `retry_history`。恢复任务仅可提交当天、同配置、带任务令牌的 `queued` 记录。提交前先持久化 `dispatching`，中断后结果未知转待核实。旧版待处理记录同样转待核实。
  - SMS 共享总额和国家限额均按视图 quota_used=1 统计。新请求 pending 临时占用，完成后按 chargeable 判定（含 delivered，回执不重复计费）。已归档拒绝按原判定保留，旧记录沿用原状态计额。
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

### 组长权限

- 员工综合报表的“所属组长”显示查询时同团队有效组长的用户名，历史日期也按当前归属显示。普通 Data Agent 的只读分配不构成组长关系。未绑定显示“—”，Excel 在 Promesas 后显示所属组长列，未绑定留空。

- 同一员工最多归属一位组长。转组时先在原组长的“数据”中取消该员工并保存，再分配给新组长。允许已有组长解绑最后一名员工并保留空名单。普通 Data Agent 可重叠查看，转为组长时重新检查整份名单，冲突时整次保存拒绝。
- 停用或删除组长（含批量删除）时，同一事务内撤销组长标记和全部员工授权。员工可立即重新分配，其他 Data Agent 的独立授权保留。重新启用不会恢复原组长标记或名单。

- 组长是 Data Agent 的可选授权。可在新增用户时直接选择组长（初始名单为空），也可在用户权限的“数据”页单独勾选，`access_grants` 使用 `group_lead` 和空资源标记，不计入员工报表授权项。报表和导出继续按原授权过滤，不开放费用。
- 系统管理员在“角色权限 → 组长”独立配置菜单。首次沿用 Data Agent 原有综合报表开关及按分配开放话单的规则。关闭综合报表同时关闭报表导出和员工改密，关闭呼叫记录同时关闭对应话单和录音接口。其他菜单不扩大授权。组长不接收普通 Data Agent 的监控消息。
- 团队管理员需同时拥有账号管理和数据分配权限。只可给同团队有效 Data Agent 分配本团队有效普通员工。组长改密要求该员工的短信、邮件及详情、话务及录音六项完整授权，不要求导出权限。团队撤销管理或数据授权后改密立即失效。
- 在员工综合报表按员工 ID 单独重置登录密码，原会话失效。操作以 `lead_password_reset` 记入员工权限历史，不记录密码。取消组长身份并保存时，清空该账户的全部员工授权，即使表单仍提交原名单。普通 Data Agent 的只读授权须另行分配，不影响其他账户。

### 管理员分级授权与国家路由

- 系统管理员在 Gestión 中分别控制成员创建、Data Agent 创建、账号管理、数据授权及各渠道分配。关闭数据授权会阻止团队管理员变更授权，已有查看范围继续有效。撤回某位员工的查看权限需在 Datos 中取消对应项。团队管理员不能创建其他自定义角色。
- 系统管理员可为团队管理员指定个人短信通道 manager_channel_id，仅限已授权的国家。该通道不会分配给成员。管理权限与个人线路独立。旧自定义角色未配置线路时也不能使用团队默认国家发送。
- 团队管理员可批量重置本团队普通员工和 Data Agent 密码。团队开启入职后也可重置人事和培训密码，预览和锁后均复核。仅人事可凭原密码自助改密并轮换会话令牌。通过格式校验后按固定分钟计数，每账号最多 5 次、每 IP 最多 30 次，和公开申请分桶计数。邮件发件映射的新增、编辑、删除和批量导入受邮件分配权限约束。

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

`GET /api/agent/report?kind=promises&export=1` 仅限有报表菜单及本队 group_lead 标记的在职组长和获培训授权的培训员。团队必须允许导出，每个账号须有完整成员授权及 read_export，培训员仅限本队有效培训池。重复的 member 参数按首次出现顺序去重，任一越权则整单拒绝；省略时按账号名升序导出全部可导出账号。

承诺数为当前账号名下 `contacts.next_follow_up_at` 非空且非纯空白的联系人条数，同一时间的多条记录分别计数。仅有承诺备注不计入。日期不限于今天，不受 Desde/Hasta 限制。承诺导出不查短信、邮件或话单，不触发 Infinity 归档。第 8 节的工作质检分类与触达口径保持独立。

`promesas-YYYY-MM-DD.xlsx` 按 VE 当日命名，仅含 Promesas 工作表。列为 Cuenta、Empleado vinculado、Promesas、Fecha de promesa VE。每账号按承诺时间升序逐条展开，时间直接使用库内 VE 本地时间，精确到秒。每行重复账号承诺总数，零承诺账号保留一行且时间留空。Total 按各账号实际条数相加，禁止对展开后的数量列求和。冻结 B2，筛选不含 Total。文本按字符串写入，不输出客户身份、联系方式、备注或员工姓名。

`/api/agent/report?kind=overview` 的 `staff_number` 表示查询时同团队且 ended_at 为空的绑定。正式档案取工号，在训档案按招聘人所属团队取培训号，无有效绑定返回空字符串。日期筛选不回溯历史绑定。仅在授权行内搜索账号或工号，不返回员工姓名或 team_id。counts_only 不查绑定或承诺数。网页默认显示 34 列，第二列为绑定员工，团队列默认隐藏，可通过显示列恢复。每位用户的 v2 列偏好以空数组表示全部显示。顶部 Promesas 汇总当前可见账号，表格可排序、可隐藏。resumen.xlsx 固定 35 列，B 列为绑定员工，C 列为团队，F 列为 Llamadas，Y 列为 Promesas，末列为累计空闲时长（`[h]:mm:ss`），文本写为字符串。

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

### 员工班次与行为提醒

- 上线使用 `deploy/release-work-watch.sh`，由数据库所有者执行 `deploy/work-watch.sql`。新增班次、在线状态、事件及接收人四张表，首次上线不回填。只记录账户和时间等必要信息，不保存客户内容、密码或会话令牌，不参与计费、额度和绩效统计。时间存 UTC 毫秒，按委内瑞拉自然日展示。
- 只有系统管理员可以在团队权限的「签到监控」页切换 work_watch。缺省关闭。首次部署指定 --initial-ak-mx 时检查团队 17 的身份和邮箱暂停状态，仅初始化 AK-MX，不覆盖已保存的开关。切换开关或解绑、转组会结束当前班次。重新进入启用团队必须重新签到。
- 启用团队的普通员工登录后须签到才能访问业务接口。未签到时只允许获取自己的登录资料、班次操作和退出等认证操作。未启用团队不发送员工心跳，不执行班次限制，不产生新的员工监控提醒。
- 午休是唯一的休息方式。仅委内瑞拉时间 12:00（含）至 18:00（不含）可开始午休。员工午休签退时退出登录，暂停心跳及业务、掉线检测。服务端从签退计至再次签到，严格超过 4200000 毫秒才记为超时。后台扫描或返岗时按同一次签退去重，通知有完整分配的普通 Data Agent，允许超时返岗。午休不计入掉线或无行为统计。lunch 记录签退时间，lunch_late 记录超时，recovered 表示返岗时间。
- 委内瑞拉时间每天 02:00 所有团队的普通员工旧会话失效，包括未开启监控的团队。管理员、Data Agent 和组长不受影响。午夜不退出。仅启用团队需再次签到。此班次边界不改变业务报表、计费或短信额度的自然日。
- 监控时段为委内瑞拉时间 [02:00, 18:00)。18:00 起停止心跳、午休检测和新增提醒，离线时长截至 18:00。允许继续工作和签到，无手动下班入口。警告按员工 ID、当前团队 ID 和报表日期统计，解绑重绑原团队保留该团队记录，换组不带入原团队警告。
- 员工主动上班或继续工作后开始计时。午休暂停提醒，关闭页面或主动退出不会下班。停用、删除、转组、变更员工角色或管理端重置密码结束该员工的监控班次，重新上班需手动开启。
- 新增联系人（含成功导入）、本系统非空且有变化的跟进备注、手动发送短信进入供应商提交记录、系统发起非失败拨号刷新计时。刷新页面、重复保存同一备注、心跳、登录及回执不算工作活动。
- Infinity 按整 3 分钟调度同步，保留两小时回查。检查工作时段内已覆盖、按通话当时员工和团队匹配的 Infinity 外呼，按实际结束时间校正，缺少结束时间时按开始时间及接通秒数估算。本地已接听且缺少结束记录的通话自发起起最多保护 15 分钟。
- `sms-work-watch.service` 常驻运行，共享卷锁限制单实例，每 15 秒检查一次。一级提醒 idle_notice 在无活动 3 分钟后等待 3 分钟核实，二级警告 idle_warning 在无活动 10 分钟后等待 3 分钟核实，均从最后有效活动起算。有分机时分别要求话单覆盖前 3 分钟、前 10 分钟。每段无活动每级最多一次，延迟扫描时只发送已核实的最高级。正式统计及警告明细只新增二级，旧 idle 保留原统计且同一时段不重新发警告。等待时恢复活动、休息、下班即取消。已发提醒不会因事后到达的供应商记录而自动改写。无记录不能直接认定离岗。
- 三分钟区间分析通过 `python -B -m scripts.idle_intervals YYYY-MM-DD` 由服务器运维只读导出。按委内瑞拉日期，在岗时从签到或最后有效活动起连续切分不重叠的 180 秒区间，恢复活动后不足 180 秒的尾段舍弃。午休、结束班次、18:00 截断。12 分钟对应 4 行，不产生额外通知或正式警告。work_activity_mark 仅追加上线后有效操作的员工 ID、当时团队 ID、班次和操作 UTC 毫秒、操作类型及话机国家，不保存客户信息，不补历史。
- 每次导出根据当时已匹配的 Infinity 外呼及本地通话重新计算，迟到话单可能改变结果。同日重复导出应按日期替换分析副本，不能把两次结果累加。pending_delay 表示区间结束后未满 3 分钟，pending_cdr 表示话单覆盖不足，分析统计仅取 verified。区间仅表示未观察到业务活动，不代表员工离岗。
- 仅已开启团队的在岗员工端约每 15 秒心跳一次，60 秒无心跳显示连接异常，180 秒确认掉线，恢复时也会补检。浏览器冻结、休眠、网络和服务中断均可能导致失联。主动退出按退出按钮请求单列，不重复记掉线；退出和异常掉线均不暂停无行为计时。短期内重新登录导致会话替换单列记录，不作为主动退出通知。
- 站内消息只发给当时拥有完整成员授权（MEMBER_BUNDLE）的普通 Data Agent 和该池所在团队全部获权培训员，读取时再次校验当前同团队有效分配及报表权限。正式组长及管理员不收消息。右上角每 10 秒轮询，每个接收人独立已读。账户警告明细仅列本人收到且当前仍可查看的消息，后分配的账户可能没有之前的提醒。
- 员工综合报表和 Excel 追加当前状态、无行为警告、主动退出、异常掉线、累计离线。管理员沿用报表范围，组长和 Data Agent 需完整成员授权。状态为查询时实时值，次数按事件发出日，离线按最后心跳（确认掉线后）或退出至恢复的区间与日期筛选范围交集累计，Excel 时间单位秒。已读不减少统计。
- 员工综合报表与 Excel 的四项无行为指标（Excel 第 32–35 列）沿用上述授权。3 分钟提醒和 10 分钟警告分别按委内瑞拉日期统计发出的 idle_notice 和 idle_warning 事件，按事件计数，多人收到同一事件只算一次。原无行为警告含旧 idle 和 idle_warning，不与新列相加。3 分钟无行为区间数按当前团队及员工 ID 汇总所选日期内的 verified 区间，累计无行为时长等于区间数乘 180 秒。页面按秒数排序，Excel 使用 [h]:mm:ss，超过 24 小时不回绕。待核实区间不计入，迟到的通话记录可能改变后续查询结果。

### 监控性能与运维
- 同一浏览器的员工标签页通过 Web Locks 和本地时间戳合并常规心跳。上班期间常规数据库心跳写入间隔约 30 秒，间隔内在共享卷 `WATCH_STATE_DIR` 保存最新心跳，扫描、报表和重连按与团队和数据库基准心跳匹配的最新时间判断。缓存写入失败时回退到数据库。部署时应用和扫描进程必须挂载同一卷。
- 未读角标只查至 100 条，超过 99 显示 99+，不限制消息列表或报表统计。成功的常规心跳 POST（HTTP 200）跳过 Nginx 和 Gunicorn 访问日志，失败请求保留。应用容器日志按 25 MB × 4 轮换，Gunicorn 工作进程按 3000 请求加 0–300 随机量回收。
- 业务优先。仅常驻扫描容器叠加 `deploy/watch-limits.yml`（最多 0.5 核、384 MiB、CPU shares 128、OOM 调整值 +500），不用于启动 Web 或 Infinity。扫描事务禁用并行查询。启动首次扫描后，每 15 秒检查同库可见的其他活跃客户端，达到 4 个或存在锁等待时跳过本轮，最多连续跳过两轮。健康时间只在扫描成功后更新。压力缓解后按实时状态复核，避免过期警告。繁忙期间提醒可能延后，间隔内已恢复活动的无行为事件不追补。心跳、班次操作及 Infinity 调度不降频。

### 团队统计和 Excel 对账

管理员统一统计及 Excel 共用按账户汇总的短信尝试、计费段、金额、今日数量和邮件数据。Excel 首表 Equipos 保留原有 16 列和已归属合计。存在期间或今日未分配短信时，另附 Sin asignar 工作表，与首表相加后核对页面总额。归档员工保留用量，不计当前人数。团队趋势按委内瑞拉最近 30 个自然日统计，UTC 下界包含、上界不含。


### 总管理员切换账号

- GET /api/auth/impersonate/targets 按 q、role、team_id、limit 查询。POST /api/auth/impersonate 仅接受 target_user_id、bypass_guards、log_mode、note。仅真实 admin 可发起，禁止嵌套。仅允许启用且未删除的非管理员，人事和培训员须在启用入职的团队，员工工号须满足 staff.accounts.eligible。切换接口限同源且响应 private, no-store。
- 签名会话保留总管自己的令牌。/api/auth/me 的 impersonation 在普通模式为 null，切换时返回双方身份、模式、真实班次及改密状态。目标沿用自身角色、团队和菜单，切换不改写目标的令牌、登录时间或 IP。锁后重新核对总管令牌及目标角色、团队、活跃状态，批量操作确认绑定本次切换。总管失效清会话并返回 401，目标失效恢复总管并返回 409 和 impersonation_ended=true。
- 工号进入 /empleado#/my-profile，其他角色进入 /panel。默认 bypass_guards=true，跳过班次、02:00 下线及首次改密拦截，禁止提交班次。false 保留真实拦截，手动午休不清空任一会话。始终禁止切换态自助改密和自动心跳。未改初始密码的工号即使绕过欢迎页也不能签发拍照令牌，已有令牌保持原状态。POST /api/auth/impersonate/exit 校验目标 X-Work-User，恢复总管视图。切换中退出登录只注销总管令牌。
- sms.impersonation 记录 IMPERSONATE_START 与 IMPERSONATE_END。来源 IP 优先采用 Nginx 覆写的 X-Real-IP。silent 为默认且不得携带非空备注，note 另记写操作的方法、路由模板、状态和双方身份。手动切回与退出登录仅记结束事件。备注单行最多 200 字，禁止输入敏感信息。日志不采集请求体、查询参数、密码、证件或令牌。业务审计按当前操作身份记录。
- 分案规则表单和列表统一使用 Nombre de la regla（规则名称），联系人与员工继续使用 Nombre（姓名）。

### 员工入职 staff v11

- v11 扩展排班与申请前后状态约束，保留旧行与最小权限。具花名册权限的管理员可对本队在职正式员工直接绑定第一或第二个空闲正式账号，复核账号占用、待审占位、风控与值班，操作人记入 bound_by，归属仍按员工组长。管理员可直编 VE 今日起排班，同一事务取消对应人日待审申请并记录审核人、时间和原因。

#### 正式员工第二个工作账户

- 组长可为在职正式员工直接绑定首个工作账户。第二个账户须通过 `request_bind` 申请，由系统管理员或具备 users、manage 的本队管理员批准或驳回。原申请人可以撤回，不能自批。培训账户仍可直接绑定两个。
- `staff_bind_requests` 按员工、账户分别限制为一条待审申请。占位不计入排班、出勤或工资。申请时间以 UTC 记录，满 10 分钟即失效。work-watch 每 15 秒扫描，绑定页读取和写入也会处理到期记录。离职、停用、转组时取消待审申请。
- 批准时复核在职、风控、排班、组长与账号权限、账户空闲及仅一个有效绑定。成功后从批准时刻起计算新绑定，写入 same_day_assign，初始未打卡。管理员每 30 秒通过 `no-checkin-alerts?with_dual=1` 只读查询授权团队的未过期待审记录。

#### 证件临时通过和复审

- 入职审核通过时可选 `provisional_id` 或 `clear_provisional_id`，二者互斥。前者在 staff_profiles 保存审核人 id_recheck_by、脱敏说明 id_recheck_note、UTC 标记时间 id_recheck_set_at。转正前 id_recheck_due_ve 为空，转正时取当日 VE 日期加 30 个自然日。后者清空四列。
- 变更审批选择临时通过时照常应用本次变更，按审批 VE 日期加 30 天，在档案和申请 provisional_until_ve 保留截止日。临时通过不能同时要求整改。正常批准含 front 的单据会清空档案标记，历史截止日保留。证件复审不改变账号状态、绑定、排班或打卡资格。
- 截止日 VE 零点起，work-watch 及个人、名册、变更队列查询先以 EXISTS 探测在职正式员工。按用户 ID 升序加锁再锁档案，复核无 open/submitted 整改和 pending 申请，按档案唯一约束生成仅含 front 的整改，due_date_ve 保留原日期，记审计。普通整改不写到期日期。管理端 recheck=temporary 查所有临时通过，recheck=due 查已到期，红色到期标记优先。

#### 报名和员工照片

- 保留 staff v8 已引入的实拍机制。保留旧令牌及照片，扩展 staff_capture_tokens.purpose，增加 staff_apply_capture_tokens 及按邀请链接和创建时间倒序的索引。运行账户仅有 SELECT、INSERT、UPDATE。cases v2、payroll v3 结构与权限不变。
- 候选人从有效招聘链接进入，自行拍摄身份证正面 front 和个人照 portrait。POST /api/staff/candidates 对所有角色返回 403。管理员仅可维护证件号、按权限查看历史资料或要求修正，documents 保存携带文件返回 403。报名及员工变更仅允许简历通过普通文件框提交，直接附照片返回 400。
- 每个拍照凭据有效 10 分钟。公开报名页仅在内存持有 viewer_token，使用 X-Capture-Token 预览和每 3.5 秒轮询，不占写请求配额。手机二维码仅供上传一次。两类令牌在库中仅存 SHA-256，校验所属邀请、招聘人、有效期和用途。状态和图片禁缓存，禁止在日志中记录明文凭据。
- 只接收 JPEG 或 PNG，原图和标准化 JPEG 均不超过 2 MiB。证件正面最长边 1600 像素、质量 88，个人照和 VE 收款核验照最长边 1280 像素、质量 85。临时对象使用 staff/v1/apply_capture/ 独立密钥路径和认证上下文。报名时在锁外解密校验摘要并重新加密上传正式对象，锁内复核并原子扣减邀请次数、消费两张照片、写档案及附件。失败回滚并补偿删除正式对象，成功即清理临时对象，过期或已用残留由每日任务重试。
- VE 和 BO 的在职已改密员工按档案及用途分别签发。front 在缺失、指定整改或临时通过且无未结单时开放。portrait_capture_id、front_capture_id 可与 VE 的 capture_id 同单使用。员工照片直接以原对象引用进入 staff_change_attachments，批准后提升至 staff_attachments。过期满七天的实拍对象仅在变更申请核验照、待审附件和正式附件三处都无引用时清理。
- 审核卡左侧为证件正面，右侧为个人照及可选的 VE 核验照。当前材料在上，待审材料在下。正式附件、待审附件及核验照支持 `?variant=thumb`。大于 80 KiB 的 JPEG 生成最长边 640 像素、质量 72 的渐进 JPEG，去除元数据。PDF、小图、证件号与未知参数保持原行为。点击放大先展示内存缩略图，再取原图，每次均鉴权、审计，响应 no-store, private 且 nosniff。关闭、离页时取消请求并释放对象 URL。
- 管理队列批量读取 existing_fields，缺失旧件不发请求。视口内按卡片顺序并发最多 4 个预览。OSS 客户端在进程内按配置复用，读取前释放事务，读取后复核身份、团队、申请状态及附件归属，审计后提交。审批写入继续排他锁定。

#### 账号归属与周排班

- `#/users` 的「绑定员工 / 组长」替代姓名列，编辑框保留姓名。GET /api/users 先限制角色和团队，批量关联当前未结束的绑定及本队有效组长授权。仅 team_member 显示 bound_employee_number（正式工号或培训号）、bound_employee_training、bound_lead_name（用户名）和 in_training_pool。正式档案按团队、在训按招聘人所属团队核对。无绑定时仍显示已分配组长或培训池。列表与按筛选导出均可按用户名、工号、培训号、组长名搜索。
- staff v7 新增 staff_duty_schedules 和 staff_duty_change_requests。前者按团队、员工、VE 日期唯一，后者同员工同日只允许一条 pending。sms_runtime 对两表仅有 SELECT、INSERT、UPDATE，对 staff_handover_log 仍只有 SELECT、INSERT。时间戳存 naive UTC，业务日与窗口均为 America/Caracas。
- GET /api/staff/schedule 按 team_id 和周一 week（YYYY-MM-DD，省略取本周，next 取下周）查询。具备员工管理、报表和 group_lead 权限的组长仅看本人在职正式员工和本人申请。本队具 users 和 manage 的 team_admin 或 admin 查看进度、每日在岗数、矩阵及待审队列。排班响应 private, no-store。
- 组长 PUT 同一路径提交 items，每项含 profile_id、work_date_ve、status（duty、off 或 absent）。2027-01-01 00:00 VE 前可直接反复保存本周和下周，之后仅周五零点至周日结束可直编下周。仅已锁定的本周可申请，日期限 VE 当日至周日，不得提前占用下周直编窗口。通过 POST /api/staff/schedule/requests 提交单日或多日调整和 1–500 字 reason。组长可 POST requests/<rid>/cancel 撤回。管理员 POST requests/<rid>/review 提交 action=approve 或 reject 和可选 review_note。批准时复核在职、团队、组长和原排班并立即写入，驳回保留原值。过期申请不得批准。直编或批准当日休息、缺勤前须先解除所有活跃工作账号绑定。转组、停用、离职或撤销组长时同步取消相关待审申请，记录处理时间及操作人。
- 显式排班优先。无记录且已正式入职的，从 confirmed_at 对应 VE 入职日至该周日默认连续值班，其他空白为漏填。2027-01-01 VE 起仅值班可绑定正式账号，休息、缺勤和漏填返回 409，培训不受影响。09:30 提醒只检查有效值班员工。
- 同日起，sms-work-watch 每轮独立扫描。00:00 起释放在职正式员工的休息、缺勤或漏填绑定，分别记 schedule_off_unbind、schedule_absent_unbind、schedule_missing_unbind，交接事件 schedule_unbind。09:40 起仅对启用 work_watch 团队的值班账号，若绑定早于 09:40 且当日零点至 09:40（含）无打卡和业务活动，则记 no_checkin_unbind、auto_0940。按用户 ID 升序锁定后复核，PG 跳过忙锁下轮重试。自动释放仅处理有效且未删除的工作账号，将关联待审申请标为 closed，随机改密、清会话、停止监控并记系统交接，不返回明文密码。
- 管理员批准非缺卡解绑或 09:30 起直接解绑非缺卡账号时必填 ruling，可附不含控制字符的 200 字以内 note。裁定按人日同事务写 payroll_unbind_rulings 并在交接备注记录 [none]、[half]（定额时附 micros 金额）或 [full]。未安装工资模块时跳过工资写入。全选缺卡时走 confirm_absence。混合审批中缺卡绑定只记 no_checkin_unbind，不写裁定或裁定备注。

#### 正式员工资料审核与整改

- 由数据库所有者显式运行 `deploy/install-staff.sql`，保留 staff 1–8 并登记 9。新增 staff_profile_corrections 和 staff_change_attachments，sms_runtime 仅有 SELECT、INSERT、UPDATE。原变更申请默认 self_change，无须批量回写。仅变更申请通过 correction_id 引用整改单。
- 仅 confirmed 且 enabled=1、未离职的员工可提交。每人最多一个 open/submitted 整改单和一条 pending 申请。除复审到期行外，花名册黄色优先，表示已提交待审核。无待审时，未改密、缺证件或有 open 整改单显示红色，其他行白底。correction=open 筛选待整改员工。组长页不提供整改或审批信息。
- admin 和具有 users、manage 的本队 team_admin 可查看正式证件号、正面、个人照、简历及旧版背面，可按需查看待审证件和附件，审批与发起整改。本队具有上述权限的 team_admin 也可通过 POST /api/staff/<profile>/documents 直接覆写正式员工证件号。保存须同源、核对 X-Work-User、锁后验证团队和 confirmed 状态、匹配 version 和 revision，并校验全局黑名单及跨团队证件指纹唯一性。所有角色均不能通过该接口写入照片。禁止用旧照片接口覆盖 OSS 附件。保存和查看均记 staff_document_log。待审证件按档案、申请和字段绑定密文，独立保存 HMAC，列表仅给出变更标记和附件字段名。不得在文本、备注或日志中填写证件号。
- 管理端 GET /api/staff/change-requests 按 team_id 隔离，响应 private, no-store。status 可选 pending（默认）、approved、rejected。q 按工号或姓名忽略大小写查询，!、% 和 _ 按字面量匹配。page 默认 1，范围 1–1000000；page_size 默认 30，范围 1–100。按申请分页，返回 requests、total、page、page_size、status。待审请求未指定两个分页参数时返回全部，page_size 至少为 30。
- 仅管理端申请记录附带 reviewed_by_name、profile_enabled、profile_revision、profile_has_pending 和 active_correction。入职与档案核验默认同屏查看证件号、正面照和员工照，缺项独立提示。审核卡进入视口才读取，待审显示当前与拟修改值，历史卡显示当前档案和审批人、委内瑞拉审批时间及备注。收款自拍按申请查看，简历按需打开。查看与修改证件分开，已有证件默认折叠编辑区。
- 在职且无待审和未结整改的员工可从花名册、详情或已通过及已驳回记录发起新整改，使用当前档案版本，不改写原审批。已驳回记录、进行中退回、员工整改表单和入职退回候选人均标红，待审标黄。
- 管理员携带 revision、非空字段集和原因发起 open 整改，可取消未提交的要求。员工须按要求一次提交全部项目，转 submitted。撤回申请恢复 open。审核通过转 resolved，驳回须填写原因，普通驳回转 canceled，要求再次整改时旧单转 superseded 并新建 open 单。管理员或组长办理离职时同事务取消全部未结申请和整改单。
- 首次补全 first_complete、按单整改 correction 和主动变更 self_change 都先进入待审。员工可申请姓名、电话、邮箱、居住地、供电及设备与工作时间问卷、个人照、简历、收款号。证件号、正面照只准补缺或按明确要求整改，另准临时通过员工提前实拍正面提交复审。供电方式和其他说明为同一整改项。BO 收款首次与修改均须确认后送审，旧 payout 接口返回 400。VE 还须消费实时核验令牌，整改时须有现存或同单提交的个人照供比对。
- 提交和批准时串行核验跨档案证件指纹、旧密文与其他员工待审指纹。本人黑名单阻断提交，其他命中仅对首次补全和整改允许带脱敏告警送审，审批前必须解除。批准时逐项复核旧文本及证件、附件版本，冲突返回 409。通过后原子更新档案、个人账号姓名、证件密文与指纹、附件引用和 revision。
- multipart 上限 12 MiB，实拍单图 2 MiB，简历 2 MiB。解码、加密上传和预览 OSS 读取在锁外进行，重新鉴权后提交，失败补偿删除新对象。审批只提升暂存引用并软删旧附件。每日仅清理 reviewed_at 满 60×24 小时、已驳回或撤回、未提升且无正式附件引用的暂存对象，成功后标记 deleted_at，失败重试。核验照保留规则独立。

#### 收款核验与历史版本

- v4 升级只新增 staff_capture_tokens（按 profile_id、created_at 倒序索引）及 staff_profile_change_requests 的 photo_object_key、photo_mime、photo_size_bytes、photo_sha256、photo_captured_at 五个可空字段。旧申请不回填，无照 VE 收款申请须驳回重提。sms_runtime 对新表仅有 SELECT、INSERT、UPDATE，staff v5 升级时未改动 cases 与 payroll，工资升级另见 payroll v3。
- 独立 worker 每日清理令牌过期满 7×24 小时且无任何变更申请引用的实时核验照。按 UTC 的 expires_at 计算，锁定令牌后复核引用并校验对象键。仅在 OSS 删除成功后清空对象键、类型、大小和摘要，补填空缺的 used_at，保留令牌行。失败留待重试。待审、已通过、已驳回及已撤回申请引用的照片均永久保留。
- 在职、已改密 VE 员工可签发一个有效期 10 分钟的拍照链接。重新签发仅作废本人同用途的前一个。数据库只存随机令牌的 SHA256，绑定用途、本人、团队和档案。匿名手机仅能上传一次，不能预览。按 IP 和令牌分别限每分钟 60、20 次。截取时间以服务端接收成功时间为准，存 naive UTC，审核页显示委内时间。
- JPEG/PNG 不超过 2 MiB，重编码为去元数据的 JPEG，加密后写入私有 OSS `staff/v1/payout_photo/`。本人提交申请时原子消费 capture_id，复制照片元数据。撤回或驳回不恢复令牌。本人预览及本队管理员、总管理员查看均写 staff_document_log。照片仅作人工比对，不能证明物理摄像头来源。

- v3 升级由所有者在 deploy/install-staff.sql 中登记 staff 4。仅新增 staff_handover_log 和 staff_handover_team_day 索引，不回填历史。运行账号仅能 SELECT、INSERT。occurred_at 为无时区 UTC，work_date_ve 为 America/Caracas 自然日。流水保存团队、组长、工作账号、来源或目标档案、操作人、打卡快照、改密标记和备注，不保存明文密码。
- 正式分号记 same_day_assign。组长在 VE 09:30 前可直接解绑本组账号，记 morning_unbind。09:30 起转为待审批申请。管理员直接解绑或批准通常记 approved_unbind，当日符合下述缺卡条件则记 no_checkin_unbind。正式解绑、随机密码散列更新、会话失效和流水在同一事务提交。人工解绑或批准仅在本次响应交付新密码。培训绑定不适用。
- VE 09:30 起，仅对开启 work_watch 的团队查询严格早于当天 09:30 生效且仍有效的正式绑定。当天 00:00 至 09:30（含两端）未签到、无活动记录的工作账号按账号计数。补签显示最早迟到时间，仍保留提醒，一键勾选跳过已补签账号。管理员和有本队员工管理权限的团队管理员可见侧栏角标、数据面板与绑定页双重红色提醒。按 VE 自然日重新计算，不回填旧记录。
- 09:30 提醒只读，09:40 起另按排班规则执行。管理员确认时在锁内复查，缺卡解绑记实际操作人、checked_in=0、password_rotated=1，适用 no_checkin_unbind 当日底薪排除规则。横幅批量确认会一并批准所选待审解绑申请，补签状态已变时整批拒绝并要求刷新。

- 老员工导入沿用花名册管理权限，模板无须导出权限，按当前团队实时列出有效组长和各国代号。每批 1–500 行，先保留手填工号并只向前推进对应序列，再按文件行序自动发号。全局风险校验、正式档案、证件加密、个人账号与 legacy_import 审核记录在同一事务提交。非空 Binance ID 按文本保留前导零，首次登录必须改密。任一行失败时整批回滚，含序号。

- 由数据库所有者显式运行 `deploy/install-staff.sql`。在事务内登记 staff v3，给 users 增加 must_change_password，给 staff_invite_links、staff_profiles、staff_lead_codes 增加 country（旧记录默认 ve）。staff_profiles 增加 portal_user_id、收款与离职字段。staff_portal_user 部分唯一索引约束一人一号。staff_profile_change_requests 保存变更前值、申请值及审批轨迹，staff_change_one_pending 限每人一条待审。sms_runtime 无 CREATE，新表仅授 SELECT、INSERT、UPDATE。运行时仅核验契约。迁移前排查重名自定义角色 staff_member，须备份并验证可恢复性，旧 v2 镜像的版本契约不接受 v3。
- 招聘链接和手工建档选择国家。委内瑞拉 ve 为默认值，居住地限 24 州，玻利维亚 bo 限 9 省。公开申请只继承链接国家。新录身份证号限 64 字符，NFKC 规范化并移除空白、点号、逗号和连字符后须匹配 [A-Za-z0-9]{4,48}。指纹和密文均使用归整后的值，不回填历史记录。保留 v2 的历史指纹归一化和密钥域。
- 人事初审 hr_review 无工号。培训员在 training_review 核对资料后 training_confirm 发 TR-XXXX，进入 in_training。training_pass 在同一事务释放全部在训绑定，由招聘人确定团队，清空 lead_id 并进入 lead_review。本队团队管理员或系统管理员选择本队有效组长，lead_approve 在一次事务内发正式工号、开个人账号并确认入职，取消终审。淘汰和退回培训必填原因。历史 final_review 仍可由相同角色确认。
- 开启 staff_onboarding 的 team_admin 可查本队 hr_review、training_review、in_training、lead_review、final_review、rejected 候选人的个人照、简历、证件正反面及证件号。优先核对档案 team_id，仅未分队时按招聘人团队判断。查看写入 staff_document_log，不增加审批动作，不放宽 HR 或培训员权限。
- GET /api/staff/links 和 /api/staff/invite-links 对上述团队管理员按创建时间倒序返回本人及本队招聘人的链接。POST 可撤销同范围内尚未撤销的链接，代建必须传本队有效 hr_recruiter 的 recruiter_id。人事仅管理自己的链接。开启入职且具备花名册权限的 team_admin 可通过 /api/staff/lead-codes 查看和配置本队组长代号。/api/permissions/* 与 /api/role-permissions/* 仍仅限 admin。
- 培训员仅在 training_review 和 in_training（含退回培训）可复核本团队 HR 招入者的自拍照、简历、证件正面和证件号，查看写入 staff_document_log。离开这两个阶段立即关闭全部附件和证件号访问。
- 审核通过可填反馈，退回或拒绝必填原因，最多 500 字，保存在 staff_review_log.note。在训队列最近一次培训流转为 return_to_training 时，培训员可见 latest_feedback，重新送审或复训后标记消失。详情 events 仅展示入职流程动作、审核人、阶段、发号、时间及反馈。
- 候选人资料与来源、培训后人员流动均在统计前排除 `source=legacy_import` 的批量导入老员工，明细、汇总、比率和 `rotacion.xlsx` 采用相同范围。来源为空的档案仍可纳入。花名册、工资核算和工作账号绑定不受影响。
- 入职分析只读，JSON 和 Excel 使用 private, no-store。admin 可跨队或指定 team_id。team_admin 与培训员按档案所属团队隔离，未分队档案按招聘 HR 所属团队判定。日期按 America/Caracas 自然日转换为 UTC 半开区间。两个入口对 admin、team_admin 均不脱敏，均不提供证件、黑名单明细或收款资料。
- GET /api/staff/candidates/archive 按 created_at 筛选。active 表示尚未确认或淘汰。来源使用档案来源，缺失时取邀请来源。淘汰环节取最后一次 reject 的原阶段。各来源淘汰率为筛选结果中 rejected 人数除以该来源人数。仅 hr_recruiter 限本人招入，离开 hr_review 后在服务端掩码电话与邮箱，保留姓名、问卷、渠道与淘汰原因。培训员无权查询。
- GET /api/staff/retention-summary 以 training_issued_at 或 confirmed_at 任一落入区间为准。仅 admin、team_admin 与本队 trainer 可查。仅 trainer 在 training_review、in_training 之外看到掩码姓名。人员流动不取联系方式、证件、住址或收款信息。export=1 与明细共用筛选及角色投影，Excel 时间为委内时间。
- 参训按有培训号、培训开始时间、培训通过记录或培训环节淘汰的档案去重。通过按曾有 training_pass，培训淘汰按从 training_review 或 in_training 拒绝。通过率和入职转化率分别为通过人数及已入职参训人数除以参训人数。入职按 confirmed_at 非空，在职须 confirmed、enabled=1 且无 resigned_at，离职按 resigned_at 非空。总离职率为已入职者中离职占比。平均在职天数取已入职者从入职到离职或查询时刻的完整天数均值。按组长、招聘 HR、培训员或来源分组，同一培训员多次经手仅计一次，多名培训员各计一次，总计仍按档案去重。
- N 日留存率（N 为 7、15、30）分母只计查询时距 confirmed_at 满 N×24 小时的人。分子只计其中当前在职或离职时已满 N×24 小时的人。各比率以小数返回，分母为零返回 null，页面显示“—”。
- GET /api/staff/candidates?history=1 按 occurred_at 倒序，最多 500 条。trainer 仅查本队本人经手档案的审核和反馈，team_admin 仅查本队（含尚未分队的本队招聘档案），admin 可跨队并按 team_id 筛选。退回清空档案归属时保留审核时的团队。其他角色禁止查询。审核记录排除 blacklist_hit、证件、联系方式、收款和账号操作日志，培训员反馈中常见电话、邮箱及证件样式的值脱敏。响应使用 private, no-store。
- action=approved 包括初审通过、确认培训、培训通过和转正式，returned 包括各阶段退回，rejected 为拒绝，all 同时包含其他允许的流程动作。date_from 和 date_to 按委内自然日取起始日零点至结束日次日零点的左闭右开区间。q 匹配姓名、培训号、工号或备注。记录展示档案当前状态和当前里程碑时间，事件时间与该次发号取自原日志。
- training_confirm 首次写 training_issued_at，lead_approve 或 final_confirm 首次写 confirmed_at，已有值保留。存库为 naive UTC，候选人和审核记录由前端转换至 America/Caracas，花名册列表、详情和 nomina.xlsx 直接返回委内时间，精确到秒。空值不推算、不回填。
- admin 和具备 users、manage 的本队 team_admin 可通过 PUT /api/staff/roster/<pid> 携带 revision 更正两项时间。接受委内日期（当天零点）或日期加时分、时分秒，日期与时间用 T 或空格分隔。空串或 null 清除，仅校验并更新提交字段，合并后入职不得早于培训。事务内向 staff_review_log 追加 edit_dates，记录操作者及修改前后的委内时间，不改原审核记录。入职时间仍参与既有绑定归属判断，更正时应核对实际入职日。
- 系统管理员和开启入职且具备花名册权限的本队 team_admin 按 (lead_id, country) 设置全球唯一代号。新代号为 1–2 位大写 ASCII 字母或数字，旧代码保留至 8 位。正式工号 X-YYY 按国家独立行锁计数，从 1 或指定的更高起点起，至少三位补零，超过 999 顺延。修改代号保留序号下界，忽略中间空缺并跳过重名登录名。离职永久占号。配置代号时扫描历史最大号，手工补录命中本队有效代号的高序号时同步推进计数器。日常发号锁定计数器，按精确工号及有效登录名逐号检查冲突。
- 审核与花名册详情仅展示同团队工作账号绑定历史，按委内瑞拉自然日汇总。员工历史操作记录链接跳至 `#/agent-report?accounts=…&start=…&end=…&team=…&staff=…`，日期固定、成员预筛，只有系统管理员可指定团队。查询依旧需要综合报表授权，链接不扩权。按日预筛不会裁剪日内分钟。
- 独立 `#/staff-roster` 只向系统管理员和具有 users、manage 的本队管理员开放。按团队、状态、国家、组长、收款、账号、待审、关键词筛选分页，支持 revision 编辑、补开、重置、注销在职状态与审批。更换组长前先解绑。正式员工照片和简历按花名册权限访问，不依赖招聘开关。team_summary 为本团队全部正式档案的全局计数，filtered_total 按筛选统计。审批队列按团队集中展示。仅管理员或另具 export 权限的花名册管理者可按当前筛选导出发薪核对 XLSX，不受分页限制，包含工号、姓名、国家、组长、状态、个人号保留截止日、Binance ID、电话、招聘 RH、培训开始时间及入职时间，均按文本写入。
- `#/lead-staff`（我的员工）仅限启用员工管理并具备 group_lead、数据与报表权限的在职 data_agent。GET /api/staff/lead-roster 只查本团队且 lead_id 为本人的 confirmed 档案。返回 ID、工号、姓名、电话、国家、在职状态、revision、委内入职及离职时间、离职原因和按账号 ID 排序的当前绑定工作账号。禁止下发证件、邮箱、收款资料、黑名单告警及审批单。
- POST /api/staff/lead-roster/<pid>/resign 须提交 1–500 字符原因、revision 和完整 account_ids（无绑定传空数组）。按用户 ID 升序锁定组长、团队、个人账号及当前工作账号，再锁档案并重查权限与归属。越权 403，已离职、版本或绑定冲突 409。辞退全天直接生效，不走 09:30 换班审批。事务内关闭全部绑定和待审解绑申请，重置工作账号密码、清会话、结束考勤，记录 approved_unbind（note=resigned）及 resign 审计。响应不含密码，不加入黑名单。个人账号从辞退时刻起保留 7×24 小时只读查薪，允许必要改密，禁止资料补填及变更申请。重新入职须另走入职流程。
- `staff_member` 新建时写入 team_creator_id，登录名为正式工号，独立于工作账户与配额、通信、结算、分机、打卡、培训池及凌晨下线。只可进入 `#/my-profile`，仅看本人照片。初始或重置密码 123456 必须先修改，8–128 位、无首尾空白、ASCII 字母/数字/可打印符号至少两类、不可沿用旧密码。IP 每分钟 30 次、账号 5 次。改密轮换令牌。重置清会话。禁止单删、批删及普通用户管理变更。
- 手工建档提供证件号时，指纹、密文及 staff_document_log 在同一事务保存。个人账号改密后，`GET /api/staff-portal/me` 的 missing_fields 只列本人缺项。证件指纹与密文必须同时存在，缺一时须与留存值匹配。身份证正面和自拍照分别认可未删除的 OSS 附件或旧版加密文档。邮箱、居住州省、备用供电方式必填，选择其他须说明。补齐接口不接收收款账号。VE 和 BO 均通过变更申请或整改流程办理收款变更。
- `POST /api/staff-portal/complete-profile` 以 multipart 一次补齐全部缺项，禁止覆盖已有值。上传照片后重新锁定本人账号及档案，复核缺项、黑名单和跨团队证件重复，暂存加密附件并写 profile_first_complete，审核通过后生效。无缺项返回 409。不会批量回填历史资料。
- Binance ID 按字符串保留前导零，非空限 [0-9]{1,32}。员工首次录入和修改均须两次输入一致且明确确认。VE 首次录入及后续修改一律经拍照审核生效，玻利维亚可暂不登记，提交时须填写并审核。联系方式、居住地及设备/供电问卷走申请，员工可撤回，本队管理员审批时复核旧值、格式及黑名单，驳回须备注。staff_review_log 仅记操作与审核信息，不记录密码。
- 离职必须填原因，按用户 ID 升序加锁后锁档案，立即以 resigned 关闭全部活跃绑定和待审解绑请求，保留历史归属。管理员办理离职时，个人账号保留至委内瑞拉次月 10 日全天，portal_access_until 为次月 11 日 04:00 naive UTC，登录和每次请求实时校验。到期禁登、清会话、禁补开和重置。管理员可在宽限期内通过 revoke-access 提前截止并清令牌，记录 portal_access_revoked，不加入黑名单。黑名单立即停用匹配个人账号并清令牌，无宽限期。


- 仅系统管理员可在团队权限中将 business_access.settings.staff_onboarding 显式设为 true，变更记入 access_history。默认关闭，关闭时同事务撤销本团队人事与培训会话，停用公开入口，保留档案、附件和流水。
- 人事与培训按 users.team_creator_id 归属启用且未归档的团队。未绑定旧账号由系统管理员补绑后才可使用。已有邀请、招聘档案或审批操作的已绑定账号不得换队。两类账号不计入催收成员、业务报表和发送额度。
- 人事仅管理本人申请，培训仅处理本团队人事的待核验与培训中申请，由本队团队管理员分配正式组长。普通重复申请及淘汰原因按招聘人所属团队或档案归属团队隔离，系统管理员可跨团队审计。
- VE 手机号经 NFKC 规范化后仅允许数字、加号、空格、连字符、括号和点号。去分隔符后按顺序移除可选的前导 +、00、国家码 58 和本地前导 0。十位号码限 412、414、416、422、424、426 开头，末七位不可全同。存储为 +58 加十位号码，按 58 加十位号码计算指纹。查重和名单匹配还兼容十位本地号码及前缀 0 的历史指纹，不回填。BO 维持原规则。
- 全平台共享有效黑名单，仅系统管理员维护原名单。公开申请、老员工导入和首登补齐命中时正常提交，在同一事务写 staff_review_log.action=blacklist_hit，note 记录命中维度和脱敏原因。首登仍拒绝全库证件重复和覆盖已有资料。后台代录统一返回 403。命中时禁止审批通过和新增工作账户绑定，管理员须先核查并显式解除。

- 招聘 RH 沿用档案或邀请链接记录的 `recruiter_id`。审批、链接、招聘漏斗和花名册按 ID 区分同名人事，展示当前去除首尾空格的姓名，空名回退用户名。花名册按所选团队提供人事选项，已删除但仍有关联正式档案的人事也可筛选。无招聘归属的老员工页面显示「—」，导出 `Reclutador` 列留空，其他名称均按纯文本写入。员工自助端不返回招聘人 ID 或姓名，不回填历史档案。
- 招聘漏斗按档案而非自然人计数。每次重新入职产生新档案。分母为该人事名下的全部申请（含淘汰），分子为当前已转正档案数（含后来停用），`conversion_rate` 返回 0 到 1，分母为零时返回 0。各阶段按当前状态计数，退回和复训不重复计算。没有招聘归属的旧花名册不进入漏斗。
- 招聘汇总可按申请创建日筛选。可单独传入 `date_from` 或 `date_to`，日期均按委内瑞拉日历日计算，含结束日。按创建时间筛选后，`counts` 反映当前阶段，`confirmed` 和 `rejected` 为当前已转正和已淘汰数。累计参训数 `trained` 按持有培训工号的档案计，含之后退回、转正或淘汰者。`training_rate` 和 `conversion_rate` 的分母均为筛选范围内该人事的申请总数，空集返回 0。
- 公开申请的审核主体是招聘链接所属人事，申请流水的操作者为空。人事历史上在后台代建的申请不得自审，可由本队团队管理员初审。手工建档兼容旧接口，不具备手机号或证件的旧档案只能在补录标识后做对应匹配。
- 培训工作账户池由管理员选团队或本队具备用户管理权限的团队管理员通过 `/api/training-accounts` 或任意本队培训员的 `/api/access/<uid>` 原子维护；后者同时校验个人授权与共享池快照，按变化分别审计，维护名单不会自动启用培训员权限。复用 `access_grants`，`subject_id=team_id=团队管理员 ID`、`capability=training_account`、`resource=成员 ID 的十进制字符串`。池与团队的 delegate_voice / delegate_sms 分别比较快照、写入和审计。仅可加入本队启用、未归档的 team_member，和正式组长的名单双向互斥。换队、换角色、停用或归档时移除账户并保留审计。旧培训员个人成员授权不会自动转成全队授权，须由管理员确认名单，保存培训员权限会清除旧个人行。
- 培训员须隶属启用 staff_onboarding、data 和 manage 的团队，并持有本团队 group_lead 标记。所有获权培训员共享本队有效池成员，实时派生 MEMBER_BUNDLE，只有个人 read_export 空资源标记和团队 export 均允许才可导出。按组长菜单控制员工概览和通话记录，监控收件箱、改密与培训绑号要求 agent-report。池成员在概览仅计一次，组长列为 Capacitación。培训员不进入正式组长名单或二审，无用户管理权限。
- 单条及批量改密仅限有效池内账户。批量接口 `POST /api/agent/members/passwords` 接受 1–500 个不重复的 user_ids，指定 password 或 random=true，锁后全量复核，整批原子更新、清会话并停止心跳。逐账户向 access_history 写 trainer_bulk_password_reset，不记录密码。随机结果只在本次响应返回，关闭后不可取回。
- 培训绑号限本团队招聘人名下 in_training 且有 TR 工号的学员，每人最多两个槽位，单账户同时仅绑一人。所有授权培训员可查看绑定人、绑定空闲池账户和解除其他培训员的在训绑定（trainer_release）。单个培训员撤权不释放共享绑定。移出池时同事务释放对应在训绑定（pool_removed），关闭团队入职、数据分配或账户管理权限时同事务释放该队在训绑定（policy_disabled）。结业和淘汰分别记 training_pass、training_reject。案件及奖金仅使用 confirmed 档案，已转正档案剔除转正前开始的绑定，旧档案无转正时间则保留正式历史。
- 培训工号按全局序列递增，退回再审沿用。正式工号按组长和国家递增，改代号保留序号并跳过历史占号。旧工号、旧绑定和历史结算不追改。
- 新建招聘链接必须选择来源。Computrabajo 和 Facebook 不允许填写标签，Recomendado 必须填写组长名字作为标签（去除首尾空白后 1–100 字符）。既有链接的来源、标签及到期时间保持不变。候选人列表和详情在原可见范围内返回档案来源，空值回退邀请链接来源，推荐标签取链接 label。两项皆空时省略，培训、团队和组长视角不额外返回联系方式或证件。
- 新链接默认有效 24 小时、限用 1 次，界面接受 1–48 整小时，接口 `ttl_minutes` 接受 1–2880 整分钟，`max_uses=0` 表示不限次数。按 UTC 分钟限流，每 IP 60 次、每令牌 20 次，GET 与 POST 共计。限流计数按固定哈希桶复用，碰撞时共用配额。生产入口须由可信代理覆盖 X-Real-IP，并对邀请路径关闭访问日志。
- 招聘时间 Marca temporal 以服务端 created_at 为准，UTC 入库、委内瑞拉时间展示。新申请姓名由名和姓用一个空格拼接，不回填旧档案。供电多选以 JSON 数组字符串存储。
- 资格提示仅统计四个问题中明确回答否的字段。旧数据缺失不视为否，提示不触发自动淘汰。公开申请命中名单仍按正常待审档案计入招聘漏斗。

### 招聘附件留存

以 UTC 的 rejected_at 为起点，满 60 × 24 小时且仍为 rejected 才进入附件清理范围。独立 worker 按委内瑞拉日调度，删除 OSS 对象后标记 deleted_at，在 staff_review_log 追加 attachment_cleanup 系统操作，不计为人工审核或招聘转化。保留档案摘要、审批流水、证件号和电话的匹配指纹、黑名单。附件预览记入 staff_document_log。此规则不改变历史统计或计费。

## 阶段 3A · 甲方分案与回款（cases v6）

### 安装和访问

- 依赖 staff v5/v6/v7/v8/v9/v10/v11。仅由数据库所有者在批准的迁移窗口用 `psql -X -v ON_ERROR_STOP=1 -f deploy/install-cases.sql` 显式安装。脚本在同一事务内新装十张表或升级至 v6，在 `module_migrations` 保留版本 1–5 并登记版本 6。升级保留历史阶段 ID、分配记录和原规则版本。Web 不自动安装，测试用 `cases.schema.init`。部署验收脚本调用 `cases.schema.contract()` 核验版本、不可变触发器、部分唯一索引和 sms_runtime 的 SELECT、INSERT、UPDATE 权限。禁止 DELETE、TRUNCATE 和转授。
- `#/case-imports`、`#/users` 的阶段管理 与 `/api/cases/*` 共用授权。系统管理员必须选择团队，可跨团队逐一管理。团队管理员仅能操作自己的团队，要求账号启用未归档、`business_access` 归属一致、`case_import === true` 且具备 manage（沿用现有缺省授权）。仅系统管理员能在团队 Permisos 开关，沿用 access_history 审计。关闭后保留所有批次与版本。普通员工、组长、招聘和培训无权访问。
- 所有查询按团队隔离，甲方代码在团队内唯一。甲方可编辑代号和名称，停用后默认隐藏，可重新启用。停用后拒绝新导入、新阶段分配及为该甲方新建规则（POST /api/cases/rules 返回 409），保留历史批次、规则、业绩与工资。币种和国家在创建时确定，避免旧金额更换口径。导入不写入通讯录、员工档案、发送流水或计费表，也不触发发送。

- 甲方在用账号数按查询时刻已生效且未结束的阶段归属去重，只计本队启用且未归档的工作账号。批次数包含已作废批次。
- `POST /api/cases/imports/headers` 为只读探测，沿用团队、case_import 和 cases v6 校验。文件上限 10 MiB，XLSX 解压上限 64 MiB，最多 256 列。可选工作表、表头行（1–50000）、导入类型和 rule_version_id。仅接受本团队已保存的 import_mapping 版本，仅读取其中 external_case_id（日汇总为 raw_agent_ref）的别名，与内置别名共同用于 CSV 分隔符判断和表头定位，不允许通过请求自定义探测别名。自动在前 15 行优先识别案件编号（日汇总为催收员），否则选非空列最多的首行。仅返回工作表名、表头行号、非空列名、规范化重名及类型对应的内置别名建议，不返回明细行、个人资料或原始异常。样本须有表头，勿将个人资料写在表头或工作表名中。疑似数据行拒绝解析，重名须更正后导入。
- 奖金阶段按启用甲方及阶段维护，团队通用选项按阶段码去重。历史规则保留原阶段值。业绩按账号阶段试算可查已停用阶段及 SIN_ETAPA，案件账龄仍按文本筛选。

### 规则版本

- cases v6 保留原有三种 kind 和批次外键。`GET /api/cases/rules` 可按 kind 过滤。规则页及归档历史只查询 bonus_tiers。导入页只处理原始文件、列微调和记住表头，不提供规则管理。
- 奖金规则 effective_from 为 VE 日期 YYYY-MM-DD，历史及省略日期的 API 请求使用 2000-01-01。日期与规则正文一同冻结。区间规则在团队、甲方、阶段、员工国家、生效日上防重，同一天的显式替代版本沿用前任检查。不同日期可并存。逐日排除未来、停用和归档版本，显式指定版本时只使用该版本。
- `/api/cases/bonus-overrides` 按团队、甲方、VE 日期和不分大小写的阶段保存目标下调，指定阶段优先于空阶段。POST 在团队锁内更新或创建，记录操作者与 UTC 时间，deactivate 软停用。GET 默认只返回有效调整，支持甲方、日期范围和 include_inactive=1。比例为 1–10000 bps，原因最多 200 字。回收率门槛直接扣减基点，件数和金额乘剩余比例向下取整。原正下限降至零时仍须严格大于零，空档丢弃，奖金和组长固定金额不变。工资按日选择提成比例，并在 bonus_detail 记录生效日及下调值。

- `case_rule_frozen` 保护版本内容。编辑向 `POST /api/cases/rules` 提交同团队同类型的 replace_version_id，允许调整甲方与阶段。原版和目标维度最大版本号取较大值加一。指定 activate_new=true 或省略该选项且源版本已启用时，原子切换目标维度的生效版本。
- `deactivate` 只停用。`archive` 记录 archived_at（UTC）及 archived_by，启用中须明确 deactivate=true。两者可重复调用。归档后禁止激活，查询默认隐藏，include_archived=1 可回查旧内容及归档时间，保留历史外键和按版本试算，归档映射不再接受新批次提交。

- 规则在团队、可选甲方、类型内递增版本，团队通用规则的 client_id 为空。API 新建默认未激活，规则页默认勾选保存后立即生效。奖金规则的激活范围还限定相同生效日。导入映射和优先级规则各自最多启用一条。启用经典奖金规则会停用该范围同一生效日的其他奖金规则。启用区间奖金规则只停用经典规则及存在相同 (bucket, country) 的整条区间规则，其他阶段和国家的独立规则继续启用。历史批次保留原版本 ID，禁止原地编辑规则。JSON 限 32 KiB、容器深度 6，拒绝未知字段，无表达式执行。
- 上传指定 rule_version_id，或传临时 override（完整映射 JSON），二者互斥。都未指定则按甲方已激活、团队已激活、自动识别顺序查找。未引用已有版本时，在同一事务写入未启用的内部快照并立即记录 archived_at 和 archived_by。勾选记住表头（remember_mapping=1）则在团队锁内将该甲方本次映射设为唯一活动映射。预览只返回推荐映射、前 20 行摘要及全表统计，不保存文件、不建版本。提交重新解析相同文件并计算统计，页面回传预览 SHA256、业务日期及规则 ID 或已识别映射。
- 同一条激活的 import_mapping 可同时配置分案和回款。每次只匹配通用字段（案件编号、催收员、币种）及当前导入类型的专属字段。显式配置的列必须全部命中且不得共用同一列，内置别名仅匹配尚未占用的列。例如 Saldo 显式映射为本金后不会再识别为应还总额，paid_date 指定为 paid_date_ve 后不会再识别为 paid_at。规范化后重复的非空表头仍拒绝导入。
- import_mapping 可选 `ignored_columns` 是字段名列表，名称须合法、互不重复且不与 columns 重叠，数量不超过字段总数。省略时沿用内置别名匹配。上传页主动清空的列不参与自动匹配，重新选择后恢复。切换表头或工作表仍保留排除项，预览和提交只传当前类型的配置，记住表头后按当前甲方自动加载。
- 上传页自动使用当前有效映射探测，优先匹配记住的表头，其次使用未被占用的推荐列。当前类型的显式列全部命中且未编辑时沿用原版本。缺列时列出未命中字段并按界面发送 override，明确清空的列不回退到内置别名。案件编号、回款金额和回款日期等必填校验仍生效。
- import_mapping 示例（金额列按货币单位填写）

```json
{
  "columns": {"external_case_id":["Caso","Contrato"], "raw_agent_ref":"Agente", "paid_amount":"Pago", "paid_at":"Fecha", "external_tx_id":"Referencia"},
  "skip_summary_rows":true, "decimal_sep":",", "date_formats":["%d/%m/%Y","%m/%d/%Y"],
  "default_currency":"MXN", "match_extension":false,
  "bucket_ranges":[{"name":"M0","min_dpd":0,"max_dpd":30}],
  "repayment_dedup_fields":["external_tx_id"]
}
```

- columns 可用字段另含 debtor_name、phone、identity、dpd、bucket、principal、total_due、currency、assigned_date、due_date、paid_date_ve。未显式设置的列按中英西别名推荐。可指定 sheet_name、header_row（从 1 开始），默认首张工作表、前 15 行找案件号表头。支持 UTF-8（含 BOM）、Latin-1 逗号或分号 CSV、只读 XLSX。限制 10 MiB、5 万数据行、256 列、XLSX 解压总计 64 MiB。空行及默认忽略的总计行不参与统计。身份证号只保留 staff.risk 同域 HMAC，电话仅留末 10 位数字。异常表只留行号、类型、必要的案件及催收员引用，不存原始行。
- priority_scoring 保留两组非负整数权重字典 dpd_weights、amount_weights 与非负整数 no_touch_days_bonus、promise_overdue_bonus。仅保存和校验规则，暂缓评分接口与优先级列表。
- cases v1 历史规则（bonus_tiers 无 mode）的 metric 为 recovery_rate（基点）或 collected_amount（micros）。buckets 是账龄名到阶梯数组的映射。每阶 min、max 为闭区间，升序不重叠，rate_bps 为 0–10000，flat_bonus_micros 为非负整数。向 rules/validate 提交 spec 和 sample（bucket、collected_amount_micros，按回收率时加 recovery_rate_bps）仅试算单一命中阶梯。结果为实收微单位乘费率基点整除 10000 加固定微单位，未达档为零。不入账、不改变结算。

### 业务日、归属和幂等

- 业务日按 America/Caracas。无时区的日期和时间按当地时间解释，带偏移的 ISO 时间先转换，时间戳落库为 naive UTC。支持 20000 至 80000 的 Excel 序列日期，默认日/月/年优先于月/日/年。分案缺日期使用批次业务日，缺批次日期取 VE 当天。回款必须有付款日期。金额用 Decimal 解析，1 单位等于 1,000,000 micros，超过 6 位小数、越界或币种不符拒绝该行。两种分隔符同现时最右符号为小数点，未配置 decimal_sep 时，1,000、1.000 等有歧义的文本金额按异常行处理。Excel 数值单元格保留原数值精度。
- 分案以团队、甲方、外部案件号、分案日去重。回款按同团队同甲方内的 dedup_key 去重，默认有交易号用 external_tx_id，否则用 external_case_id、paid_date_ve、paid_amount_micros 的规范 JSON 计算 SHA256。可显式固定其中一组，指定交易号时空值报错。同日同金额多笔回款应固定使用交易号，累计表各期保持同一去重规则。仅有效分案、未作废回款参与去重。
- 工号优先（忽略大小写），其次团队成员用户名，显式 match_extension 才允许分机。分案日与仅有日期的回款按 VE 自然日匹配，绑定开始早于次日零点且结束晚于当日零点（或尚未结束）即有重叠。同一自然人多段绑定合并，多人或无匹配则待核。取次日零点前最近的组长审批。含明确时刻的回款（含 00:00）仍按 [started_at, ended_at) 精确匹配，取当时已生效的组长。新回款异常通过 detail 的 :date_only 标记保留日期精度，供手动补绑使用。保留原账号、自然人和组长快照。既有绑定表没有组长历史列，按业务时刻取最近的本团队审批目标组长，缺记录时用档案本团队组长。手动调组未留流水时无法保证复原旧组长。用户名、分机以本团队账号现有标识查找。回款关联付款日及以前最近的未作废同甲方案件，无催收员时继承分案归属。
- 未匹配行保留并登记异常。以同团队工号人工补绑，缺案件的回款需先导入对应分案再补绑。异常 ID 复用对应业务行的 UUID，解决后记录操作者与时间。导入时统计为快照，总行数等于有效（含未匹配）、重复、错误之和，金额只汇总有效行。分案优先 total_due，缺失取 principal，回款取严格正数 paid_amount。
- 提交按团队加锁，同团队、甲方、类型下已提交的相同文件 SHA256 拒绝再提交。批次与明细、异常同事务写入。作废要求原因，记录人和时间，仅将批次及其明细标为 voided，保留异常与版本，可重导。仍被有效回款引用的分案须先作废相应回款批次，防止悬空归属。

### 甲方绩效日报汇总（daily_summary）

- case_daily_summaries 以团队、甲方、VE 业务日期、催收员原始标识和阶段去重，后两项按 lower 比较。日期缺省用表单业务日期。催收员必填，分案单数、催回笔数、催回金额至少填一项，零有效。数量为非负整数，金额按甲方币种存整数 micros，创建和更新时间用 naive UTC。整批作废释放唯一键。
- include_extensions 默认关闭。导入时冻结有效回款笔数和金额，开启时各自加上展期笔数和金额。reported_rate_bps 仅留作参考，试算和工资均按有效回款和分案重新计算。日报与逐笔明细直接累加，同一业务不可重复使用两种来源。
- 仅查本队标识和对应日期的归属。本队可识别但未唯一匹配的行登记 unmatched_staff，可补挂本队工号。未知标识为 external，仅参与外部排名比较，不进入异常、业绩总额、员工薪资或组长提成。有效行包含已匹配、未匹配和外部参照，批次统计保留导入时快照。
- 日报账龄若匹配甲方阶段代码则统一大小写。按账户阶段计算时，日报优先取业务日账户阶段，缺失时回退到日报账龄。逐笔分案和回款沿用原规则。

## 阶段 3B · 账户阶段与业绩奖金试算

cases v6 沿用原有权限和既有数据。系统管理员必须指定团队，团队管理员须拥有本队 case_import 与 manage。所有查询限定该团队的一个甲方，委案额、回款额沿用该甲方币种，区间奖金按员工国家定币种。日期按 America/Caracas 自然日，含首尾日。指定规则版本必须属于本团队、当前甲方或团队通用且类型相符，可试算未激活版本。未指定时，试算、导出和工资共用生效规则选择逻辑。甲方专属规则优先，团队通用规则补齐缺失的 (bucket, country)。同一优先级按生效日期、版本号、ID 降序取首个匹配项。首条为经典规则时仅按该条试算，经典规则不参与算薪。试算的 rule 保留首条元数据，active_rules 列出所选规则，工资奖金明细 rule_id 指向实际命中的版本。无规则返回 rule=null，奖金为零。所有计算使用整数，超出 JS 安全整数的 JSON 值以十进制字符串传输。分析操作不改数据、不派案、不触发短信或外呼、不计费。

### 账户阶段

- 用户管理按团队导出启用工作账号。字典覆盖本队活跃甲方下全部启用阶段。指定阶段时必须同时填写 Cliente 和 Etapa，按甲方代码与阶段代码组合精确定位。Excel 导入每批 1–2000 行，以精确用户名定位，忽略姓名、工号和组长参考列。阶段码区分大小写，空白或 SIN_ETAPA（忽略大小写）解除当前阶段。行备注优先于统一备注。按下述同一时间线规则先关闭旧段再开新段，相同阶段跳过，未列账号不变。时间冲突或校验失败时全批回滚。两种导入均要求纯值 XLSX，文件最大 2 MiB，解压后最多 20 MiB。

- 甲方阶段字典 `case_stages` 按 sort_order、code 升序展示。代号为 1–32 位 ASCII 字母、数字、点、下划线或连字符，保留 SIN_ETAPA。团队内同一甲方的代号忽略大小写唯一。停用只影响新分配，重新添加同名阶段复用原 ID。历史 v1 阶段的 client_id 为空，保留给历史归属，不提供给新分配。
- 甲方 Excel 每批 1–500 行，按本团队甲方代码合并，同文件名称、国家、币种须一致。Etapas 按中英文逗号、分号或换行拆分，首个中英文冒号分隔代码与名称，缺省名称为代码，排序从 1 开始。已有甲方保留原资料，仅增补、更新或恢复列出的阶段。停用甲方、国家或币种冲突、任一行错误均整批拒绝。
- 用户创建和阶段分配同事务提交，编辑不传 stage_id 保持已有分配，传空字符串或 null 表示解除。批量建号按行内 cliente + etapa 优先，两列都空时沿用批次默认阶段。四列旧模板仍可用。
- `case_account_stages` 记录团队、账号、阶段、分配人、备注与 UTC 半开区间 [started_at, ended_at)。每个团队账号最多一条未关闭记录。仅可批量分配本队启用且未归档的 team_member。每批最多 500 个账号（去重前）。先查团队权限和账号归属，再按用户 ID 顺序加锁，锁内复核权限与账号状态，重复分配跳过，换阶段先结束再新增，传 null 解除。生效日按 VE 零点换算，省略时取当前 UTC，不允许早于最新区间起点或已解除的结束时刻。未来生效的分配到时才计入当前人数。
- `stage_source=account_stage` 为默认口径。委案按 assigned_date、回款按 paid_date_ve 各自计算 VE 日的 UTC 区间 [lo, hi)。仅取当前甲方或 client_id 为空的历史阶段，按同队 account_id 匹配 started_at < hi 且 ended_at 为空或大于 lo 的非空区间。仅一个不同阶段时采用其 code。无匹配或同日跨不同阶段均记为 SIN_ETAPA。回款缺账号时，仅当回款与关联委案的员工档案 ID 相同且非空，才继承委案账号，仍按回款日判定阶段。委案或回款仍缺账号时，按档案查本团队与业务日重叠的历史绑定，对每个账号分别判定当天阶段。单账号或多个账号结果一致时采用该结果。缺档案、无绑定、阶段不一致或部分账号未配置均归 SIN_ETAPA。以上回退仅用于只读试算，不回写原始归属。`case_bucket` 改用委案账龄，回款沿用关联分案账龄。bucket 参数按所选口径精确过滤。

### 业绩与奖金

- 汇总、下钻和导出共用 lead_id 与 q（工号、姓名、组长、账号、原始员工标识，最多 120 字）等行级过滤。员工以导入时组长归属汇总，可列多个组长。工作账号只从本团队读取，缺失时沿用原始员工标识。`GET /api/cases/performance/details` 支持 staff_profile_id 与 detail_bucket。日报按原行，分案及回款按日期、人员、账号、阶段、原账龄及批次归集。只投影员工、账号、批次和指标，不返回借款人字段。
- daily_bonus_micros 逐日按有效回款判档后累加，采用与工资相同的当日目标，未含工资专属出勤、节日及调整项。区间试算按末日有效规则与整段指标判档，仅单日查询套用当日下调。特殊日按实际有业绩记录的日期去重。混合币种分别合计 USDT、BOB。
- CSV 默认保留原列并追加 accounts、daily_bonus_micros。format=xlsx 输出四张表。Origen 通过是否计入展期计算有效回款，Diario 按日期、人员和阶段汇总，Resumen 再汇总 Diario，单阶段不重复，多阶段小计不参与总计。两表按比例截断至基点并引用 Reglas_bonos 的门槛、开闭符号与奖金。特殊场景单列原始与调整后目标。公式预存后端计算值，外部文本均以字符串写入，不解析为公式或链接。

- GET `/api/cases/performance` 默认本月首日至今天。委案取 assigned_date 范围内 active 的应还及件数。回款独立取 paid_date_ve 范围内 matched 的实收及笔数，即使对应委案在期外也计入。回款账龄取关联分案。按分案、回款各自保存的 staff_profile_id（默认，跨账号合并）或 lead_id 汇总。作废排除，未匹配行、缺少员工或所选归属的记录只计入 unmatched_count 与 unmatched_amount_micros（未归属委案应还与回款实收合计），不计入个人或组长合计。
- 旧版无 mode 规则仅供 cases v1 历史试算。每个主体、每个阶段或账龄分别计算。回款率基点为实收 micros × 10000 整除委案 micros，分母为零取零。展示实际值，recovery_rate 阶梯匹配最高取 10000，collected_amount 按实际实收 micros 匹配。沿用 simulate 的闭区间阶梯，奖金为实收 micros × rate_bps 整除 10000 再加 flat_bonus_micros，无规则或未命中取零。主体奖金累加各阶段或账龄结果，总奖金累加各主体结果，汇总回款率按汇总金额重新计算。
- cases v4 的 bonus_tiers 使用 mode=interval。按阶段或账龄及员工国家精确匹配 (bucket, country)，只允许 ve（USDT）和 bo（BOB）。不设通用国家，缺少国家或未命中时奖金为零。组长视角下同一组长含两国员工时，未筛国家则该组长及下属阶段不试算，bonus_micros=0，bonus_currency=null。按国家筛选后重新聚合计算。
- 员工、组长、阶段及 CSV 明细带 bonus_currency，汇总分别累计 bonus_usdt_micros 和 bonus_bob_micros。仅一种币种时 bonus_currency 及 bonus_micros 为该币种与合计，多币种时分别为 null 和 0，界面分列金额，禁止跨币种相加。
- 区间指标为实收金额 micros、金额催回率 bps、有效回款笔数或个数催回率 bps。个数催回率为有效回款笔数 × 10000 整除有效委案笔数。两种比率分母为零取零，汇总后重算，区间试算不截断超过 100% 的比率。上下界使用显式开闭符号，可缺首档下限或末档上限。每档包含 min、min_op、max、max_op 和 bonus_micros，固定提成模式可加 tl_bonus_micros。四种指标只用于命中判断，每次命中直接取该档固定奖金（−(2^63−1) 至 2^63−1 的整数 micros），不按比例或笔数乘算。全程整数试算，不入账。
- GET `/api/cases/performance/export` 使用相同筛选与试算逻辑。UTF-8 BOM CSV 每个主体一行，含 staff_country 和 count_recovery_rate_bps，buckets 为分阶段或分账龄 JSON，文本前导公式字符加单引号转义。导出不含证件、手机号或原始导入行。

## 员工工资与奖金逐日明细账（payroll v4）

### 存储与访问

- 本模块提供实时查询，不做结算或转账。依赖 staff v5/v6/v7/v8/v9/v10/v11 和 cases v2、v3、v4、v5 或 v6。由数据库所有者显式执行 `deploy/install-payroll.sql`，在单事务内支持新装及 v1–v3 升级。module_migrations 保留 payroll 1–3，登记 4。已有组长配置默认为 points，金额原值不变，不回填出勤。重复安装保留各版本记录。若仍存在 payroll_periods、payroll_entries、payroll_daily_items 任一旧表，契约检查拒绝通过，须由数据库所有者先清理旧版表。sms_runtime 对七表仅有 SELECT、INSERT、UPDATE，不得转授、删除、截断、建表、创建引用或触发器。
- admin 指定团队，team_admin 须为本队活跃管理员且有 case_import、manage。写操作按用户 ID 升序锁操作人与团队并复验会话和授权。团队导出（含日薪模板）还要求 export。员工端要求有效 staff_member、完成首登改密、未拉黑并在 staff 允许的访问期限内，仅展示本人，隐藏作废项、调整 ID 和内部操作人。响应禁止缓存。
- 每个 stage=confirmed 的员工每个 VE 日显示一行，包括无业务日及离职员工。时间戳存 naive UTC，业务日使用 America/Caracas。按周为 ISO 周一至周日（YYYY-Www），按半月为 1–15 日和 16 日至月末（YYYY-MM-H1/H2）。提供含本期在内的最近 26 期，也支持指定对齐起止日期，最多 16 天。周期只用于筛选，不创建周期实体或工资快照。同一天在两种查询中读取相同的绑定、裁定、调整和业务数据。**历史显示会随生效标准、激活规则、档案、绑定、阶段、委案、回款、裁定和调整变化。** 如需保留某次查询结果，可导出当次工作簿。

### 底薪与裁定

- 按 America/Caracas 自然日计算至今天（含）。周薪和半月薪均保留完整日历，未来日不推算绑定、阶段、解绑裁定、底薪、计薪天数、绩效奖、实际积分或组长提成。周期积分目标仍等于每日目标乘以完整周期日数，已结束周期口径不变。

- payroll_daily_rates 以团队、阶段、员工国家及生效日唯一，按不晚于业务日的最新标准计日薪，缺标准为 0。模板只列本队活跃甲方下有启用账号在用的活跃阶段。按当前正式绑定员工国家列行，没有绑定员工时列 VE、BO 两行。导入最多 500 行，跳过空新日薪，按甲方代码、阶段代码、国家和生效日校验，不接受同批重复键或公式。金额非负且最多六位小数。整批通过才写入，同键覆盖。
- VE 日的 UTC 半开区间为 [lo,hi)。只计 confirmed_at 之后（含该时刻）的正式绑定，confirmed_at 为空时兼容历史记录。要求 started_at < hi 且 ended_at 为空或大于 lo。多账号按绑定开始时间倒序取首个有重叠阶段的账号，阶段按开始时间最新优先。每人每日最多一份底薪，无绑定日为 0。
- 当日 09:30 VE 及之前的 morning_unbind 和当日 no_checkin_unbind、schedule_off_unbind、schedule_absent_unbind、schedule_missing_unbind（包括延迟执行）对应绑定不计当日底薪、不触发裁定，其他绑定与此前日期独立计算。只统计其余重叠绑定中 lo < ended_at < hi 的最晚解绑时间，零点结束不触发次日裁定。payroll_unbind_rulings 以团队、档案及 VE 日期唯一，记录裁定人和 UTC 时间。仅实际解绑日可更新，否则返回 409。无记录 pending 暂按全额计并显示待确认。none、half、full 分别为不扣、半勤、全扣，计 2、0、0 个半天。半勤按缺勤计，休息日为零，否则按 custom_base_micros（0 至标准日薪的整数）发放，历史或未填 NULL 时按每人日薪整除 2。非半勤金额必须为 NULL。半勤及全扣积分为零。两者均扣除绩效奖、排名奖和对应组长提成，不参与排名比较。no_checkin_unbind 当日无其他有效绑定且无显式考勤记录时默认 absent，底薪、奖金、排名奖与积分均为零，可在薪资页覆盖考勤。

- 通过 staff.attribution.payroll_schedules 读取显式缺勤，无工资页显式考勤时按 absent 处理。排班缺勤人数统计截至 VE 今日。
- 每年 VE 12-25 和 01-01 截至当日的有效出勤（present 且非 half/full）按双倍计底薪、正绩效档、排名奖、积分和正固定组长提成。比例提成基于实际奖励，负档和手动调整不变。标准日薪及排名奖写入值始终单倍，编辑使用 rank_base_micros，显示和导出使用实发值。按件指标或零委案金额且有件数时导出件数回收率。

### 奖金与调整

- 按 VE 日、甲方、员工、账户阶段逐组计算后累加。包括有历史业务的停用甲方。委案按 assigned_date 和 active，金额优先 total_due_micros 再取 principal_micros。回款按 paid_date_ve 和 matched，以付款笔数、实际回款额为准。阶段沿用 cases v2 的同人委案账号回退、绑定重叠、甲方隔离与 SIN_ETAPA 兜底。金额和笔数催回率各自为回款 × 10000 整除委案，分母 0 时为 0。
- 合并当前激活的甲方 bonus_tiers，缺失的阶段与国家组合由团队通用区间规则补齐。只有 interval 规则计入工资，按阶段和员工国家精确命中固定 bonus_micros，未命中为 0。逐日分别判档后累加；案件绩效报表同时展示按日累计和区间试算。未匹配提示按本队期间内非作废且未 matched 或无员工档案的回款计数。已匹配但阶段为 SIN_ETAPA 的回款单独提示。两个提示均不随员工筛选缩小。
- 按甲方、VE 日、阶段及同一排名指标比较，internal_candidate 表示本队并列最高。存在外部参照时 external_top_value 为外部最高值，本队第一且不低于该值才是 external_candidate 和 candidate（全团队第一），否则本队第一标为 Top2。无外部数据时两个外部字段为空，candidate 沿用本队第一。候选提示不自动发放排名奖。
- payroll_adjustments 按团队、档案及 VE 日期登记 allowance 补贴或 deduction 扣款，日期不晚于 VE 今日，正整数 micros，原因去首尾空白后 1–200 字。按员工国家记录币种、创建人和时间。作废记录保留作废人和时间，重复作废返回 409。只累计未作废项。
- 期间实发 = max(0, 底薪合计 + 绩效奖代数和 + 排名奖合计 + 补贴合计 − 扣款合计)。员工期间超额扣款 deduction_excess_micros = max(0, 扣款合计 − 底薪合计 − 绩效奖代数和 − 排名奖合计 − 补贴合计)，在员工行、详情和两张分币种员工表提示，不再从实发中扣减。管理页按团队和周期加载一次，员工筛选与分币种汇总在本地完成，切换团队、周期或写入后刷新。全程整数 micros，1 单位 = 1000000 micros，溢出返回 400。委内瑞拉按 USDT、玻利维亚按 BOB，不做汇率换算。团队和组长按国家分币种汇总，绝不跨币种相加。导出使用同一筛选条件，VE_USDT、BO_BOB、Resumen_Lideres、Detalle_diario 四页均写入纯文本，保留 Binance ID 前导零。

### 每日标记与组长工资

- payroll_daily_marks 每队每人每 VE 日仅一条。默认 present。off 和 absent 的当日底薪、计薪天数、绩效奖（含未达标扣款）、阶段积分均为 0。人工排名奖与补扣款独立。acta_halves 按半次记录，累计展示，不影响薪资。员工自助只读本人薪资、出勤、裁定与有效调整，隐藏 ACTA、组长工资、内部 ID、操作人和业务判档明细。
- 每甲方、阶段、日期，按有有效业务且出勤的本队员工比较规则指标。无规则或同组指标不同则统一按实收金额；并列最高均提示，不含 SIN_ETAPA。提示不自动发奖。Top1（外部第一）、Top2（内部第一）每日互斥，可清除。按当日底薪阶段和员工国家从 payroll_stage_settings 取默认金额，允许根据账号数手动调整，保存当日金额，后续修改默认值不覆盖已确认金额。
- 新保存的区间规则按员工国家锁定组长奖金。BO（BOB）必须为 tl_mode=percent、tl_rate_bps=1000，禁止逐档填写 tl_bonus_micros。按员工当日绩效奖与排名奖之和的 10% 计算，合并同一比例的奖励后以整数 micros 向下取整，排名奖只按底薪阶段计一次。VE（USDT）必须为 tl_mode=fixed，禁止 tl_rate_bps，命中档位取带符号的 tl_bonus_micros，未填为 0。历史规则按原配置读取，不补写或重算其规则定义。
- 同一团队内，区间规则新建和复制按（甲方、阶段或账龄、员工国家、生效日期）查重。团队通用规则单独判重，未启用的已保存版本也占用组合。复制后必须消除所有重复组合。编辑替换排除源版本，归档后立即释放该版本的占位。
- 每位出勤员工每日按底薪阶段、国家取一次 points_weight_hundredths，100 表示 1 分。按档案所属组长、国家分别汇总实际积分与提成。payroll_lead_configs 选择同团队、组长、国家、周期类型且 effective_from 不晚于期末的最新配置。缺少配置时底薪为零并提示。组长应发 = 组长底薪 + Bono TL，USDT 与 BOB 分开计算。每日多甲方业绩按甲方币种单列。
- `period_base_micros` 在 weekly 为周底薪，基数天数 B = 7。在 semimonthly 为月薪基数，B = 当月实际日历天数（28、29、30 或 31）。旧半月配置按原金额作为月薪基数读取，升级前应核对是否需另设生效配置。金额全程使用整数 micros，每期只在最后整除一次。
- `pay_mode=points` 为默认积分制。日目标 T 必须大于零，展示目标为 T × 当期完整日历天数；计薪分母 `points_denominator_hundredths` 为 T × B。底薪 = 基数 × 截至 VE 今日实际积分 // (T × B)，不封顶。员工关键词与待裁定筛选仅改变可见员工贡献及提成，不改变目标和分母。
- `pay_mode=protected` 按组长本人上班天数计薪，日目标固定为零。计薪起点取期初和配置生效日的较晚者，终点取期末和 VE 今日的较早者，含首尾，空区间计零。底薪 = 基数 × 上班半天数 // (2 × B)。员工筛选不折减保护底薪，Bono TL 仍按可见员工原规则累加。例如 31 天月份月薪 600，下半月满勤 16 天得 309.677419，休半天得 300.000000。
- `payroll_lead_daily_marks` 按团队、组长和 VE 自然日唯一，不分国家。缺省或 present 计 2 个半天（双旦计 4 个），half 计 1，off 与 absent 计 0。管理端可查询当期每日标记，仅可修改截至 VE 今日的考勤，updated_at 存 naive UTC。组长本人出勤不改变员工考勤、积分和提成。员工门户不返回组长配置、考勤或薪资。
- 未传员工关键字且未筛选待裁定时，按组长和国家筛选纳入期末已有配置、名下零员工的在职组长，员工合计为零。Excel 的 Resumen_Lideres 与页面同口径，显示计薪方式、保护期上班天数与基数天数、积分、目标、底薪、提成、应发及配置状态。

### 阶段录入与统计查询补充
- 甲方阶段允许仅填代号，新增默认同名且排序为 0，编辑省略字段保留原值。旧名称和批量模板继续兼容。
- 短信总量复用同一范围的逐日统计，按报表时区将筛选日期转成 UTC 左闭右开区间。对账或分时查询异常时标记 degraded 并返回错误编号，降级值不得作为真实业绩或写入缓存。
- 联系人先连接可见号码尾号集合再聚合，最新排序无活动筛选时仅用当前页。PG16 隔离 EXPLAIN ANALYZE 对比（20 万条数字号码，5 万不同号码，20 个目标键）：旧两层 HashAggregate 各输出 5 万组，新 Hash Join 命中 80 行、聚合 20 组。无用户条件时仍有顺序扫描，选择性高的成员查询另以真实路由 EXPLAIN 检查 created_by 索引。

## 员工独立入口
个人工号仅从 /empleado 登录，管理和工作账号使用 /panel。共用 POST /api/auth/login 限流，密码正确后才判定入口，拒绝时不轮换会话。首次改密前禁止访问个人资料。花名册和我的员工仅对在职者提示未建个人账号或待改密、缺证件指纹或密文或正面照。组长只接收待办布尔值，不得下发证件资料。
