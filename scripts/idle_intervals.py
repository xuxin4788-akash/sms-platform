"""Read-only daily analytics. Run inside app with python -B -m scripts.idle_intervals YYYY-MM-DD."""
import argparse
import csv
import json
import os
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

import infinity_archive
from watch import core as watch

INTERVAL_MS = 180000


def coverage_spans(db, routes):
    spans = defaultdict(list)
    for cfg in routes():
        source, cc = infinity_archive.source(cfg),cfg['country']
        span = db.execute("""SELECT first_start,through_utc FROM infinity_progress
            WHERE source=? AND country=?""",(source,cc)).fetchone()
        if span and span['first_start'] and span['through_utc']:
            spans[cc.lower()].append((watch.epoch(span['first_start']),watch.epoch(span['through_utc'])))
    return spans


def report_counts(db, people, lo, hi, now, routes, parse_time):
    """Aggregate the same verified slots as the daily export, in scoped batches."""
    counts = Counter()
    if not people:
        return counts
    first, stop = watch.epoch(lo), min(now + 1, watch.epoch(hi))
    if first >= stop:
        return counts
    ids = tuple(people)
    scope = ','.join('?' for _ in ids)
    # Only visit dates with marks. Use integer division on both PostgreSQL and SQLite.
    days = db.execute(f"""SELECT DISTINCT (a.at_ms-14400000)/86400000 AS day_id
        FROM work_activity_mark a JOIN users u ON u.id=a.uid AND u.team_creator_id=a.team
        WHERE a.at_ms>=? AND a.at_ms<? AND a.uid IN ({scope})""", (first,stop,*ids)).fetchall()
    if not days:
        return counts
    spans = coverage_spans(db, routes)
    for r in days:
        day = (datetime(1970,1,1)+timedelta(days=int(r['day_id']))).date().isoformat()
        for uid,_,_,_,_,status in intervals(db,day,now,routes,parse_time,members=ids,spans=spans):
            if status == 'verified':
                counts[uid] += 1
    return counts


def intervals(db, day, now, routes, parse_time, *, members=None, spans=None):
    # Each marker belongs to its original membership and shift, never to a renamed account.
    midnight = datetime.strptime(day,'%Y-%m-%d') + timedelta(hours=4)
    begin = watch.epoch(midnight) + 2*watch.HOUR
    end = min(now, begin + 16*watch.HOUR)
    if end <= begin:
        return
    timelines = defaultdict(list)
    query = "SELECT a.* FROM work_activity_mark a"
    if members is not None:
        if not members:
            return
        query += " JOIN users u ON u.id=a.uid AND u.team_creator_id=a.team"
    query += " WHERE a.at_ms>=? AND a.at_ms<=?"
    if members is not None:
        query += " AND a.uid IN (" + ",".join("?" for _ in members) + ")"
    for r in db.execute(query+" ORDER BY a.at_ms",(begin,end,*(members or ()))).fetchall():
        timelines[r['uid'],r['team'],r['shift_ms']].append(r)
    if not timelines:
        return
    def stamp(ms):
        return infinity_archive.stamp(datetime.fromtimestamp(ms/1000,timezone.utc).replace(tzinfo=None))
    lo,hi = stamp(begin),stamp(end)
    calls = defaultdict(list)
    if spans is None:
        spans = coverage_spans(db, routes)
    staff = sorted({uid for uid, _, _ in timelines})
    params = ','.join('?' for _ in staff)
    for c in db.execute(f"""SELECT account_id, team_id, started_at, seconds, answered, raw_json
            FROM infinity_cdr WHERE started_at>=? AND started_at<? AND binding='matched'
            AND account_id IN ({params}) AND team_id IS NOT NULL""",(lo,hi,*staff)).fetchall():
        raw=json.loads(c['raw_json'])
        if str(raw.get('direction','')).strip()!='2':
            continue
        at=watch.epoch(c['started_at'])
        actual=parse_time(raw.get('endtime'))
        finish=min(end,at+(c['seconds']*1000 if c['answered'] else 0))
        if actual:
            actual_ms=watch.epoch(actual)
            if at<=actual_ms<=end:
                finish=actual_ms
        calls[c['account_id'],c['team_id']].append((at,finish))
    for c in db.execute(f"""SELECT created_by,initiated_at,finished_at,status FROM voice_records
            WHERE initiated_at>=? AND initiated_at<? AND provider='infin8linx'
            AND created_by IN ({params}) AND status<>'failed'
            AND (finished_at IS NOT NULL OR status='answered')""",(lo,hi,*staff)).fetchall():
        at=watch.epoch(c['initiated_at'])
        if c['finished_at']:
            finish=min(end,max(at,watch.epoch(c['finished_at'])))
            calls[c['created_by'],None].append((at,finish,False))
        else:
            finish=min(end,at+900000)
            calls[c['created_by'],None].append((at,finish,True))

    for (uid,team,shift),marks in timelines.items():
        limit=min((m['at_ms'] for m in marks if m['kind']=='stop'),default=end)
        points=[(m['at_ms'],m['at_ms'],m['phone_country']) for m in marks if m['kind']!='stop']
        if not points:
            continue
        cdr_calls=calls.get((uid,team),[])
        for at,finish in cdr_calls:
            if finish>shift and at<limit:
                points.append((max(at,shift),min(max(at,finish),limit),None))
        for at,finish,synthetic in calls.get((uid,None),[]):
            if synthetic and any(abs(c_at-at)<=60000 for c_at,_ in cdr_calls):
                continue
            if finish>shift and at<limit:
                points.append((max(at,shift),min(max(at,finish),limit),None))
        cursor = points[0][0]
        country = points[0][2]
        points.sort(key=lambda point:(point[0],0 if point[2] is not None else 1))
        for at,finish,cc in points+[(limit,limit,None)]:
            while cursor+INTERVAL_MS<=at:
                until=cursor+INTERVAL_MS
                if now<until+watch.VERIFY_MS:
                    status='pending_delay'
                elif country and not any(a<=cursor and b>=until for a,b in spans[country]):
                    status='pending_cdr'
                else:
                    status='verified'
                yield uid,team,shift,cursor,until,status
                cursor=until
            cursor=max(cursor,finish)
            if cc is not None:
                country=cc


def main():
    import psycopg2
    from scripts.audit_overview_scope import helpers
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('day',nargs='?',help='YYYY-MM-DD, America/Caracas (default today)')
    parser.add_argument('--summary',action='store_true',help='Check intervals and show counts only')
    args=parser.parse_args()
    conn=psycopg2.connect(os.environ['DATABASE_URL'],connect_timeout=5)
    try:
        conn.set_session(readonly=True,isolation_level='REPEATABLE READ')
        api=helpers(conn)
        db=api['get_db']()
        db.execute("SET LOCAL statement_timeout='30s'")
        check=db.execute("""SELECT current_setting('transaction_read_only') AS ro,
            count(*)>0 AND bool_and(is_active IS FALSE) AS paused FROM email_config""").fetchone()
        if check['ro']!='on' or not check['paused']:
            raise SystemExit('Read-only mode or mail pause not confirmed')
        now=watch.clock()
        day=args.day or (datetime.fromtimestamp(now/1000,timezone.utc)-timedelta(hours=4)).date().isoformat()
        rows=list(intervals(db,day,now,api['_real_infin8linx_rows'],api['_parse_cdr_datetime']))
    finally:
        conn.rollback()
        conn.close()
    if args.summary:
        print('VE',day,'read_only on | mail paused | ROLLBACK')
        totals=defaultdict(Counter)
        previous={}
        for uid,team,shift,start,end,status in sorted(rows,key=lambda r:(r[0],r[3])):
            if end-start!=INTERVAL_MS or start<previous.get(uid,shift) or start<shift or end>now:
                raise SystemExit(f'Invalid or overlapping interval: employee {uid}, team {team}')
            previous[uid]=end
            totals[team][status]+=1
        print('team verified pending_delay pending_cdr')
        for team,c in sorted(totals.items()):
            print(team,c['verified'],c['pending_delay'],c['pending_cdr'])
        print('employees',len(previous),'intervals',len(rows),'invalid 0')
        return
    out=csv.writer(sys.stdout)
    out.writerow(['employee_id','team_id','shift_ms','start_ms','end_ms','status'])
    out.writerows(rows)


if __name__=='__main__':
    main()
