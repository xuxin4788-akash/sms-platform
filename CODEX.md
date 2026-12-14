# CODEX.md — Codex CLI 工作指引（本项目专用）

Codex 在本仓库中的操作守则。**先读本文件，再读 AGENTS.md（工程规范）与 DATA_SPEC.md（数据口径）**。三者冲突时以实际代码为准，并回写更新文档。

## 项目一句话

团队型 SMS 营销管理平台（西班牙语 UI），Flask + PostgreSQL/SQLite + 原生 HTML/CSS/JS SPA，生产跑 Docker（Gunicorn + Nginx + PostgreSQL）。代号 pagoserve。

## 常用命令（Codex 可执行，禁止用 npm/yarn）

```bash
pip install -r requirements.txt          # 安装依赖
python -m py_compile app.py              # 后端快速语法检查（改完 app.py 必做）
node --check static/js/app.js            # 前端快速语法检查（改完 app.js 必做）
python app.py                            # 开发运行（读 DEPLOY_RUN_PORT，默认 5000）
gunicorn -c gunicorn.conf.py app:app     # 生产 WSGI
```

> 环境变量：`DEPLOY_RUN_PORT`（监听端口，禁止硬编码）、`COZE_PROJECT_DOMAIN_DEFAULT`（对外域名）、`DATABASE_URL`（未设=SQLite dev）。

## 数据口径铁律（高优先级）

- **时区**：系统展示=委内瑞拉时间（America/Caracas, UTC-4）；数据库存储=UTC；Infinity 原始话单时间按**北京时间（+8，INFINITY_CDR_TZ_HOURS 可调）**解析。
- 转换入口（app.py）：`parse_infinity_time`（Infinity原始→UTC）、`_utc_to_ve`（DB UTC→VE 展示）、`_voice_ts_to_ve`（Infinity→VE）、`_voice_cdr_window`（VE 日历日→运营商窗口，精确不盲扩）。
- **展示层不要在前端二次转时区**——后端已转成 VE 字符串，前端直接显示（防二次偏移）。
- 所有统计/对账/计费指标必须按 `DATA_SPEC.md` 口径执行，禁止自行发明公式。

## 关键文件地图

| 文件 | 职责 |
|------|------|
| `app.py` | 全部 Flask 路由 + DB 抽象 + 时区/话单解析（语音相关：`parse_infinity_time`~`_voice_cdr_window` 区域；回调：`/api/voice/cdr`、`/api/voice/cdr/status`） |
| `static/js/app.js` | SPA 逻辑（hash 路由、voice CDR 三页 `renderVoiceCdr` / `renderVoiceCdrStats` / `renderExtensionStats`、`voiceCdrStatsDrillDown`） |
| `templates/index.html` | SPA 壳 + 侧边栏；改前端后**必须 bump** `app.js?v=cdrcbX` 版本号 |
| `templates/landing.html` | 公开落地页 |
| `DATA_SPEC.md` | 数据口径唯一权威 |
| `AGENTS.md` | 工程规范 + 完整 API 表 |

## Git 工作流（遵守，自动执行）

- **唯一主干 `main`**，不建分支、不切分支。
- 完成修改并通过验证后，**必须** `git add -A && git commit && git push origin main`——push 触发生产 webhook 自动部署，不等用户要求。
- commit message 用 Conventional Commits（feat/fix/docs/chore + scope），中文摘要优先。

## 修改纪律

1. **先读后写**：改动任何文件前先读取现状；改 `_parse_cdr_datetime` 等共享函数时先看调用链，避免破坏回调/查询两条链路的一致性。
2. **时区敏感改动必须双链路核验**：GetBill 主动查询 与 CDR 回调 对同一通话的时间必须一致（各自原始→UTC→VE）。
3. **边界**：秒级 `date_to` 是包含式的（不该 -1s）；裸日期 `YYYY-MM-DD` 才收整到 23:59:59。
4. **测试**：改完跑 `python -m py_compile` + `node --check`；涉及时间函数，用真实样例断言（北京→VE 偏移 -12h）。
5. **勿动**：`.coze`、`gunicorn.conf.py`、`Dockerfile`、`docker-compose.yml`、`nginx/`、`asterisk/` 的部署骨架除非明确要求。
6. **日志**：排障看 `/app/work/logs/bypass//app.log`、`console.log`、`dev.log`；新增日志也写该目录，不写 `/tmp`。

## 明确禁忌

- 不 mock 集成接口、不伪造成功响应；集成失败走真实错误处理。
- 不泄露任何密钥/token/密码（包括 git remote 中的 token）到代码、日志或回复。
- 不新建其他分支；不删除历史提交。
- 不硬编码端口（用 `DEPLOY_RUN_PORT`）与域名（用 `COZE_PROJECT_DOMAIN_DEFAULT`）。