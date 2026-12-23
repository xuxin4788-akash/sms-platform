from flask import Response
from flask import g
from flask import jsonify
from flask import request
from functools import wraps
from types import SimpleNamespace
import json
import time


def install(app, deps):
    get_db = deps.get_db
    get_db_type = deps.get_db_type

    # ---------------------------------------------------------------------------
    # Stats response cache (15 minutes, DB-backed, shared across Gunicorn workers)
    # Only read-only aggregate panels are cached; list/CRUD endpoints (contacts,
    # groups, records management) always hit the database and stay real-time.
    # ---------------------------------------------------------------------------
    STATS_CACHE_TTL_SECONDS = 15 * 60


    def _now_ts():
        return int(time.time())


    def _stats_cache_get(cache_key):
        """Return cached payload dict if fresh, else None. Best-effort: any DB
    error simply disables caching for this request (never breaks the panel)."""
        try:
            db = get_db()
            row = db.execute(
                "SELECT payload, expires_at FROM stats_cache WHERE cache_key=?",
                (cache_key,),
            ).fetchone()
            if not row:
                return None
            expires = row['expires_at']
            if int(expires or 0) < _now_ts():
                return None
            return json.loads(row['payload'])
        except Exception:
            get_db().rollback()
            return None


    def _stats_cache_set(cache_key, payload):
        try:
            db = get_db()
            body = json.dumps(payload, ensure_ascii=False, default=str)
            expires = _now_ts() + STATS_CACHE_TTL_SECONDS
            if get_db_type() == 'postgres':
                db.execute(
                    "INSERT INTO stats_cache (cache_key, payload, expires_at, created_at) "
                    "VALUES (?, ?, ?, NOW()) ON CONFLICT (cache_key) DO UPDATE SET "
                    "payload=EXCLUDED.payload, expires_at=EXCLUDED.expires_at, created_at=NOW()",
                    (cache_key, body, expires),
                )
            else:
                db.execute(
                    "INSERT INTO stats_cache (cache_key, payload, expires_at, created_at) "
                    "VALUES (?, ?, ?, datetime('now')) ON CONFLICT(cache_key) DO UPDATE SET "
                    "payload=excluded.payload, expires_at=excluded.expires_at, "
                    "created_at=datetime('now')",
                    (cache_key, body, expires),
                )
            db.commit()
        except Exception:
            try:
                db.rollback()
            except Exception:
                pass


    def invalidate_stats_cache():
        """Clear all cached stats (e.g. after a forced DR sync or billing change).
    Next request to each panel repopulates its entry."""
        try:
            db = get_db()
            db.execute("DELETE FROM stats_cache")
            db.commit()
        except Exception:
            try:
                get_db().rollback()
            except Exception:
                pass


    def stats_cache_namespace(namespace):
        """Decorator: cache a GET stats view for STATS_CACHE_TTL_SECONDS.
    Cache key = namespace + user id + role + sorted query string. ?refresh=1
    forces a recompute. The cached payload gains a `cached`/`cached_at` marker.
    The wrapped function must return a plain dict (it will be jsonified)."""
        def decorator(fn):
            @wraps(fn)
            def wrapper(*args, **kwargs):
                force_refresh = request.args.get('refresh') in ('1', 'true', 'yes')
                qs = json.dumps(sorted((k, v) for k, v in request.args.items() if k != 'refresh'))
                uid = getattr(g, 'user', None)
                uid = uid['id'] if uid else 0
                role = (getattr(g, 'user', None) or {}).get('role', 'anon')
                team = (g.user or {}).get('team_creator_id') if role != 'team_admin' else uid
                cache_key = f"{namespace}|u{uid}|{role}|{team}|{qs}"
                if not force_refresh:
                    hit = _stats_cache_get(cache_key)
                    if hit is not None:
                        hit['cached'] = True
                        return jsonify(hit)
                result = fn(*args, **kwargs)
                # Accept either a plain dict or a Flask Response (jsonify). Only
                # successful JSON object payloads are cached.
                status = 200
                if isinstance(result, tuple):
                    resp, status = result[0], result[1]
                else:
                    resp = result
                payload = None
                if isinstance(resp, dict):
                    payload = resp
                elif isinstance(resp, Response) and status == 200 and resp.is_json:
                    try:
                        payload = resp.get_json()
                    except Exception:
                        payload = None
                if status != 200 or not isinstance(payload, dict) or payload.get('degraded') or payload.get('error'):
                    return result
                payload['cached'] = False
                payload['cache_ttl_minutes'] = STATS_CACHE_TTL_SECONDS // 60
                _stats_cache_set(cache_key, payload)
                return jsonify(payload)
            return wrapper
        return decorator

    return SimpleNamespace(
        STATS_CACHE_TTL_SECONDS=STATS_CACHE_TTL_SECONDS, _now_ts=_now_ts,
        _stats_cache_get=_stats_cache_get, _stats_cache_set=_stats_cache_set,
        invalidate_stats_cache=invalidate_stats_cache,
        stats_cache_namespace=stats_cache_namespace
    )
