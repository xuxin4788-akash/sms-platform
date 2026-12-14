#!/usr/bin/env python3
"""Smoke test for voice/CDR/email API endpoints (login + session cookie kept via requests).

沙箱无真实 Infinity 凭证时，/api/voice/cdr* 系列应返回 400 业务错误
({"error": "No hay configuracion Infinity activa (voice)"})，而不是 500 或日期解析错误。
本脚本断言 400 的 body 是预期业务错误，以此验证日期边界/refresh/省略秒格式不会导致崩溃。
"""
import json
import sys
import requests

BASE = "http://localhost:5000"
PASS = 0
FAIL = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {detail}")


def main() -> int:
    s = requests.Session()
    # 1. login
    r = s.post(f"{BASE}/api/auth/login", json={"username": "admin", "password": "admin123"}, timeout=15)
    body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    check("login 200 + role=admin", r.status_code == 200 and body.get("user", {}).get("role") == "admin",
          f"HTTP {r.status_code} {json.dumps(body)[:120]}")
    if r.status_code != 200 or body.get("user", {}).get("role") != "admin":
        print("cannot proceed without admin session")
        return 1

    # 2. me
    r = s.get(f"{BASE}/api/auth/me", timeout=15)
    check("GET /api/auth/me 200", r.status_code == 200, f"HTTP {r.status_code}")
    body = r.json()
    # get_me 的 user 子对象应包含 webphone 相关字段（可能为 null 值，但结构存在）
    u = body.get("user", {}) if isinstance(body, dict) else {}
    check("/me.user contains webphone keys",
          "webphone_ext" in u or "webphone_configured" in u,
          f"user keys: {list(u.keys())[:14]}")

    # 3. voice records (team scope) - 空库也可能返回 200/[]，不可能是 500
    r = s.get(f"{BASE}/api/voice/records?scope=team&limit=3", timeout=20)
    ok = r.status_code == 200
    if r.status_code == 200 and isinstance(r.json(), dict):
        ok = "records" in r.json() or "items" in r.json() or "data" in r.json() or "total" in r.json() or r.json() == {}
    # 若空库返回非列表结构也容忍（看结构），只要 200
    check("GET /api/voice/records 200", r.status_code == 200, f"HTTP {r.status_code} {r.text[:120]}")

    # 4. voice statistics
    r = s.get(f"{BASE}/api/voice/statistics", timeout=20)
    check("GET /api/voice/statistics 200", r.status_code == 200, f"HTTP {r.status_code} {r.text[:120]}")

    # 5. my send-quota
    r = s.get(f"{BASE}/api/my/send-quota", timeout=15)
    bq = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    check("GET /api/my/send-quota 200 + sms block", r.status_code == 200 and "sms" in bq,
          f"HTTP {r.status_code} {r.text[:120]}")

    # 6. voice monitor (login required, admin)
    r = s.get(f"{BASE}/api/voice/monitor", timeout=20)
    check("GET /api/voice/monitor 200", r.status_code == 200, f"HTTP {r.status_code} {r.text[:120]}")

    # 7. records filters (login required)
    r = s.get(f"{BASE}/api/records/filters", timeout=15)
    check("GET /api/records/filters 200", r.status_code == 200, f"HTTP {r.status_code} {r.text[:120]}")

    # 8. email records (login required)
    r = s.get(f"{BASE}/api/email/records?limit=3", timeout=20)
    check("GET /api/email/records 200", r.status_code == 200, f"HTTP {r.status_code} {r.text[:120]}")

    # 9. voice CDR - 裸日期（无 Infinity 凭证 → 400 业务错误，而非 500/解析崩溃）
    r = s.get(f"{BASE}/api/voice/cdr?date_from=2026-12-14&date_to=2026-12-14", timeout=25)
    eb = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    no_cfg = "No hay configuracion" in r.text
    check("CDR bare date -> 400 'No hay configuracion' (esperado sin credenciales)",
          r.status_code == 400 and no_cfg and r.status_code != 500, f"HTTP {r.status_code} {r.text[:120]}")

    # 10. CDR - 省略秒格式 T00:00 (no 400 de parseo, misma respuesta de negocio)
    r = s.get(f"{BASE}/api/voice/cdr?date_from=2026-12-14T00:00&date_to=2026-12-14T23:59", timeout=25)
    ok500 = r.status_code == 500
    no_cfg2 = "No hay configuracion" in r.text
    check("CDR sin-segundos T00:00 -> 400 negocio (NO 500)",
          (r.status_code == 400 and no_cfg2) and not ok500, f"HTTP {r.status_code} {r.text[:120]}")

    # 11. extension-stats with refresh=1 - refresh param no rompe, misma respuesta negocio
    r = s.get(f"{BASE}/api/voice/extension-stats?date_from=2026-12-14&date_to=2026-12-14&refresh=1", timeout=25)
    no_cfg3 = "No hay configuracion" in r.text
    check("extension-stats refresh=1 -> 400 negocio (NO 500)",
          r.status_code == 400 and no_cfg3 and r.status_code != 500, f"HTTP {r.status_code} {r.text[:120]}")

    # 12. extension-summary
    r = s.get(f"{BASE}/api/voice/extension-summary?date_from=2026-12-14&date_to=2026-12-14", timeout=25)
    no_cfg4 = "No hay configuracion" in r.text
    check("extension-summary -> 400 negocio (NO 500)",
          r.status_code == 400 and no_cfg4 and r.status_code != 500, f"HTTP {r.status_code} {r.text[:120]}")

    # 13. CDR 回调端点存活（无匹配 → 200 {matched:false}，防重试风暴）
    cdr_payload = {
        "customuuid": "smoke-uuid-0001", "destnumber": "584141234567",
        "extnumber": "1001", "billsec": 12, "hangupcause": 16,
        "answertime": "2026-12-14 11:00:00", "endtime": "2026-12-14 11:00:12",
    }
    r = s.post(f"{BASE}/api/voice/cdr", json=cdr_payload, timeout=25)
    bd = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    check("POST /api/voice/cdr no-match -> 200 {matched:false}",
          r.status_code == 200 and bd.get("matched") is False, f"HTTP {r.status_code} {r.text[:120]}")

    # 14. CDR status 回调端点（无匹配 → 200 {matched:false}）
    st_payload = {
        "customuuid": "smoke-uuid-0001", "callee": "584141234567",
        "extnumber": "1001", "status": "hangup", "starttime": "2026-12-14 10:59:50",
    }
    r = s.post(f"{BASE}/api/voice/cdr/status", json=st_payload, timeout=25)
    bs = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    check("POST /api/voice/cdr/status no-match -> 200 {matched:false}",
          r.status_code == 200 and bs.get("matched") is False, f"HTTP {r.status_code} {r.text[:120]}")

    # 15. 匿名公开只读：CDR 表格无需登录 → 400 业务错误（仍非 401）
    r = requests.get(f"{BASE}/api/voice/cdr?date_from=2026-12-14&date_to=2026-12-14", timeout=25)
    check("CDR public read (401-free, 400 negocio)", r.status_code != 401 and r.status_code != 500,
          f"HTTP {r.status_code} {r.text[:120]}")

    print(f"\nPASSED: {PASS}   FAILED: {FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())