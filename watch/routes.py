"""Flask work endpoints, preserving names used by request guards."""
from datetime import datetime
from flask import g, jsonify, request
from . import core
from .core import LUNCH_MS, current, epoch, remember, shift
from .events import audiences, inbox_allowed

def install(app, get_db, login, lock, permissions):
    @app.route('/api/work/shift', methods=['GET','POST'])
    @login
    def work_shift():
        user, db = g.user, get_db()
        uid, team = user['id'], user['team_creator_id']
        if user['role']!='team_member' or not team:
            return jsonify(error='Acceso denegado'),403
        if request.method=='POST':
            data = request.get_json(silent=True)
            if not isinstance(data,dict) or set(data)!={'phase'}:
                return jsonify(error='Solicitud inválida'),400
            return shift(db,user,data['phase'])
        return jsonify(phase=g.watch_phase)


    @app.post('/api/work/pulse')
    @login
    def work_pulse():
        user, db = g.user,get_db()
        if user['role']!='team_member':
            return jsonify(error='Acceso denegado'),403
        uid, team = user['id'], user['team_creator_id']
        if g.watch_now >= g.watch_end:
            return jsonify(phase='closed')
        if g.watch_phase=='off':
            return jsonify(phase='off')
        state = db.execute('''SELECT w.phase,w.since_ms,p.beat,p.exit_ms FROM work_watch w
            LEFT JOIN work_presence p ON w.uid=p.uid AND w.team=p.team
            WHERE w.uid=? AND w.team=?''',(uid,team)).fetchone()
        if not state or state['phase']!='working':
            if g.watch_phase=='lunch':
                return jsonify(phase='lunch',deadline=g.watch_start+LUNCH_MS)
            return jsonify(phase=state['phase'] if state else 'off')
        if not state['exit_ms'] and remember(uid,team,state['beat'],core.clock()):
            return jsonify(phase='working')
        lock(db,uid)
        if not current(db,user):
            return jsonify(error='Sesión expirada'),401
        core.pulse(db,user,core.clock(),regular=True)
        phase = db.execute('SELECT phase FROM work_watch WHERE uid=? AND team=?',
                           (user['id'],user['team_creator_id'])).fetchone()
        db.commit()
        return jsonify(phase=phase['phase'] if phase else 'off')

    @app.route('/api/work/watch',methods=['GET','POST'])
    @login
    def work_watch():
        user,db = g.user,get_db()
        uid = user['id']
        if user['role']!='data_agent' or not inbox_allowed(
                user, bool(db.execute("SELECT 1 FROM access_grants WHERE subject_id=? AND capability='group_lead' AND resource=''",
                                      (uid,)).fetchone()), permissions(user)):
            return jsonify(error='Acceso denegado'),403
        team = user['team_creator_id']
        ids = [mid for (tid,mid),agents in audiences(db,uid).items() if tid==team and uid in agents]
        member = request.args.get('member','')
        if member:
            if member not in map(str,ids):
                return jsonify(error='Acceso denegado'),403
            ids = [int(member)]
        if not ids:
            return jsonify(rows=[],unread=0,total=0) if request.method=='GET' else (jsonify(error='Sin acceso'),403)
        marks = ','.join('?' for _ in ids)
        scope = f""" FROM work_inbox i JOIN work_event e ON i.eid=e.eid
                   JOIN users m ON m.id=e.uid AND m.team_creator_id=e.team
                   WHERE i.agent=? AND e.team=? AND e.uid IN ({marks})"""
        args = (uid,team,*ids)
        if member and request.args.get('day'):
            from datetime import timedelta
            try:
                lo = epoch(datetime.strptime(request.args['day'],'%Y-%m-%d')+timedelta(hours=4))
                hi = epoch(datetime.strptime(request.args['end'],'%Y-%m-%d')+timedelta(days=1,hours=4))
            except (ValueError,KeyError,OverflowError):
                return jsonify(error='Fecha no válida'),400
            scope+=" AND e.kind IN ('idle','idle_warning') AND e.issued>=? AND e.issued<?"
            args+= (lo,hi)
        if request.method=='POST':
            data = request.get_json(silent=True)
            eid = data.get('eid') if isinstance(data,dict) else None
            if not isinstance(eid,str) or not eid or len(eid)>32:
                return jsonify(error='Solicitud inválida'),400
            filt = '' if eid=='all' else ' AND e.eid=?'
            changed = db.execute("""UPDATE work_inbox SET seen=? WHERE agent=? AND seen IS NULL
                AND eid IN (SELECT e.eid"""+scope+filt+')',
                (core.clock(),uid,*args,*(() if not filt else (eid,)))).rowcount
            db.commit()
            return jsonify(changed=changed)
        if 'badge' in request.args:
            # The bell shows 99+. Never fetch message bodies or count read history.
            unread = db.execute("SELECT COUNT(*) AS n FROM (SELECT 1"+scope+
                " AND i.seen IS NULL LIMIT 100) pending",args).fetchone()['n']
            response = jsonify(unread=unread)
            response.headers['Cache-Control']='private, no-store'
            return response
        counts = db.execute("SELECT COUNT(*) AS total,COUNT(i.seen) AS viewed"+scope,args).fetchone()
        offset = request.args.get('offset',0,type=int)
        if not 0<=offset<=2147483647:
            return jsonify(error='Página inválida'),400
        if 'unread' in request.args:
            scope+=' AND i.seen IS NULL'
        rows = db.execute("""SELECT e.eid,e.kind,e.uid,m.username,e.anchor,e.issued,e.recovered,i.seen"""
            +scope+' ORDER BY e.issued DESC,e.eid LIMIT 30 OFFSET ?',(*args,offset)).fetchall()
        result = jsonify(rows=[dict(r) for r in rows],total=counts['total'],unread=counts['total']-counts['viewed'])
        result.headers['Cache-Control']='private, no-store'
        return result
