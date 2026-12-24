"""Read-only recruitment and retention projections. Never export raw profiles."""
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from io import BytesIO
import json
import re

from core.spreadsheet import attachment
from core.time_utils import ve_day_utc_bounds
from . import application, reviews, workflow
from .risk import StaffError, redact_note

TRAINING = ('training_review', 'in_training')
WINDOWS = (7, 15, 30)
COMMON = """p.id,p.full_name,p.stage,p.country,p.number,p.training_number,
    p.training_issued_at,p.confirmed_at,p.rejected_at,p.recruiter_id,
    COALESCE(NULLIF(TRIM(r.full_name),''),r.username) AS recruiter_name,
    COALESCE(NULLIF(p.source,''),i.source,'') AS source,
    (SELECT e.from_stage FROM staff_review_log e WHERE e.profile_id=p.id AND e.action='reject'
     ORDER BY e.occurred_at DESC,e.id DESC LIMIT 1) AS rejected_stage"""
TEAM = 'COALESCE(p.team_id,r.team_creator_id)'


def identifier(value):
    if not re.fullmatch('[1-9][0-9]{0,9}', value) or int(value)>2147483647:
        raise StaffError()
    return int(value)


def profiles(db, user, params, permissions, *, archive):
    role = user['role']
    if role not in ('admin','team_admin','hr_recruiter' if archive else 'trainer'):
        raise StaffError(403)
    workflow.scope(db,user,permissions)
    where, args = ["COALESCE(p.source, '') <> 'legacy_import'"], []
    if role!='admin' and 'team_id' in params:
        raise StaffError(403)
    if role=='hr_recruiter':
        where.append('p.recruiter_id=?')
        args.append(user['id'])
    elif role!='admin' or 'team_id' in params:
        team = (identifier(params['team_id']) if role=='admin' else
                user['id'] if role=='team_admin' else user['team_creator_id'])
        if not team:
            raise StaffError(403)
        where.append(TEAM+'=?')
        args.append(team)
    if role!='hr_recruiter' and 'recruiter_id' in params:
        where.append('p.recruiter_id=?')
        args.append(identifier(params['recruiter_id']))
    if 'country' in params:
        where.append('p.country=?')
        args.append(application.country(params))
    start,end = params.get('date_from'),params.get('date_to')
    if any(d is not None and not re.fullmatch('[0-9]{4}-[0-9]{2}-[0-9]{2}',d)
           for d in (start,end)) or (start and end and start>end):
        raise StaffError()
    try:
        bounds = ve_day_utc_bounds(start,end)
    except (ValueError,OverflowError):
        raise StaffError() from None
    ranges = []
    for col in (('created_at',) if archive else reviews.DATES):
        tests = []
        for op,value in zip(('>=','<'),bounds):
            if value:
                tests.append(f'p.{col}{op}?')
                args.append(value)
        if tests:
            ranges.append(' AND '.join(tests))
    if ranges:
        where.append('('+' OR '.join(ranges)+')')
    joins = ''
    if archive:
        fields = 'p.created_at,p.reject_reason,i.label AS invite_label,' + ','.join('p.'+k for k in application.COLUMNS)
        stages = {'all':'1=1','active':"p.stage NOT IN ('confirmed','rejected')",
                  'confirmed':"p.stage='confirmed'",'rejected':"p.stage='rejected'"}
        stage = params.get('stage','all')
        if stage not in stages:
            raise StaffError()
        where.append(stages[stage])
    else:
        if 'lead_id' in params:
            where.append('p.lead_id=?')
            args.append(identifier(params['lead_id']))
        fields = """p.lead_id,COALESCE(NULLIF(TRIM(l.full_name),''),l.username) AS lead_name,
            p.enabled,p.resigned_at,p.resign_reason,t.id AS trainer_id,
            COALESCE(NULLIF(TRIM(t.full_name),''),t.username) AS trainer_name,
            EXISTS(SELECT 1 FROM staff_review_log h WHERE h.profile_id=p.id
                   AND h.action='training_pass') AS passed"""
        joins = f"""LEFT JOIN users l ON l.id=p.lead_id
            LEFT JOIN (SELECT DISTINCT e.profile_id,u.id,u.full_name,u.username,u.team_creator_id
              FROM staff_review_log e JOIN users u ON u.id=e.actor
              WHERE u.role='trainer' AND e.from_stage IN ('training_review','in_training')
              AND e.action IN ('training_confirm','training_pass','retrain','return_to_hr','reject')
            ) t ON t.profile_id=p.id AND t.team_creator_id={TEAM}"""
    rows = db.execute(f"""SELECT {COMMON},{fields} FROM staff_profiles p
        LEFT JOIN users r ON r.id=p.recruiter_id
        LEFT JOIN staff_invite_links i ON i.id=p.invite_link_id AND i.recruiter_id=p.recruiter_id {joins}
        WHERE {' AND '.join(where)} ORDER BY p.created_at DESC,p.id""",tuple(args)).fetchall()
    # Preserve microseconds and the same naive UTC representation on both engines.
    return normalized(rows)


def normalized(rows):
    for row in rows:
        item = dict(row)
        for key,value in item.items():
            if key.endswith('_at') and value:
                item[key] = str(value)
        yield item


def ratio(n,d):
    return n/d if d else None


def archive(db,user,params,permissions):
    items = []
    groups = defaultdict(Counter)
    q = params.get('q','').strip().casefold()
    for item in profiles(db,user,params,permissions,archive=True):
        power = item['power_backup']
        try:
            item['power_backup'] = json.loads(power or '[]')
        except ValueError:
            item['power_backup'] = [power]
        if user['role']=='hr_recruiter' and item['stage']!='hr_review':
            phone,email = item['contact_phone'] or '',item['email'] or ''
            item['contact_phone'] = phone[:4]+'****'+phone[-2:] if len(phone)>7 else '***'
            item['email'] = email[:1]+'***@'+email.split('@')[-1] if '@' in email else '***'
            for key in ('reject_reason','power_backup_other','invite_label','source'):
                if item[key]:
                    item[key] = redact_note(item[key])
        if 'source' in params and params['source']!=item['source']:
            continue
        if q and not any(q in (item[k] or '').casefold() for k in
                         ('full_name','training_number','source','reject_reason')):
            continue
        items.append(item)
        group = groups[item['source']]
        group['total'] += 1
        for stage in ('rejected','confirmed'):
            group[stage] += item['stage']==stage
    return dict(items=items,summary_by_source=[
        dict(source=k,**v,rejection_rate=ratio(v['rejected'],v['total'])) for k,v in groups.items()])


def metrics(items):
    counts = {key:sum(i[key] for i in items) for key in
              ('trained','training_failed','passed','confirmed','active','resigned')}
    hired = [i for i in items if i['confirmed']]
    counts.update(pass_rate=ratio(counts['passed'],counts['trained']),
                  conversion_rate=ratio(sum(i['trained'] for i in hired),counts['trained']),
                  resignation_rate=ratio(sum(i['resigned'] for i in hired),len(hired)),
                  average_days=ratio(sum(i['days'] for i in hired),len(hired)))
    for n in WINDOWS:
        key = f'retention_{n}'
        eligible = [i[key] for i in hired if i[key] is not None]
        counts[key+'_eligible'] = len(eligible)
        counts[key] = ratio(sum(eligible),len(eligible))
    return counts


def classify(item, now):
    hired = item['confirmed_at']
    left = item['resigned_at']
    failed = item['stage']=='rejected' and item['rejected_stage'] in TRAINING
    trained = bool(item['training_issued_at'] or item['training_number'] or failed or item['passed'])
    if not (trained or hired or item['stage'] in TRAINING):
        return False
    active = item['stage']=='confirmed' and not left and item['enabled']==1
    del item['enabled']
    item.update(trained=trained,training_failed=failed,passed=bool(item['passed']),
                confirmed=bool(hired),active=active,resigned=bool(left))
    if hired:
        start = datetime.fromisoformat(str(hired))
        duration = (datetime.fromisoformat(str(left)) if left else now)-start
    item['days'] = max(0,duration.days) if hired else None
    for n in WINDOWS:
        threshold = timedelta(days=n)
        item[f'retention_{n}'] = (bool(active or (left and duration>=threshold))
                                  if hired and now-start>=threshold else None)
    return True


def retention(db,user,params,permissions):
    rows = profiles(db,user,params,permissions,archive=False)
    status = params.get('status','all')
    dimension = params.get('group_by','lead')
    if status not in ('all','active','resigned','training_failed') or dimension not in ('lead','trainer','recruiter','source'):
        raise StaffError()
    trainer = identifier(params['trainer_id']) if 'trainer_id' in params else None
    unique = {}
    # Multiple trainers can handle one profile. Count it once overall and once per trainer.
    for row in rows:
        trainer_id, name = row.pop('trainer_id'), row.pop('trainer_name')
        item = unique.setdefault(row['id'], row)
        if 'trainers' not in item:
            item['trainers'] = []
        if trainer_id:
            item['trainers'].append(dict(id=trainer_id,name=name))
    now = datetime.utcnow()
    items,groups,reasons = [],defaultdict(list),Counter()
    for item in unique.values():
        if trainer and not any(t['id']==trainer for t in item['trainers']):
            continue
        if not classify(item,now) or (status!='all' and not item[status]):
            continue
        if user['role']=='trainer' and item['stage'] not in TRAINING:
            name = item['full_name'].strip()
            item['full_name'] = name[:1]+'***'
            for k in ('resign_reason','source'):
                value = item[k] or ''
                if name:
                    value = re.sub(re.escape(name),'***',value,flags=re.IGNORECASE)
                item[k] = redact_note(value)
        items.append(item)
        if item['resigned']:
            reasons[item['resign_reason'] or '—'] += 1
        if dimension=='trainer':
            keys = [(t['id'],t['name']) for t in item['trainers']]
        elif dimension=='source':
            keys = [(None,item['source'])]
        else:
            keys = [(item[dimension+'_id'],item[dimension+'_name'])]
        for key in keys or [(None,None)]:
            groups[key].append(item)
    return dict(items=items,summary=metrics(items),group_by=dimension,resignation_reasons=reasons,
                breakdown=[dict(id=k,name=v,**metrics(group)) for (k,v),group in groups.items()])


MEASURES = {
    'trained':'Capacitados', 'training_failed':'Descartados en capacitación',
    'passed':'Capacitación aprobada', 'pass_rate':'Tasa de aprobación',
    'confirmed':'Contratados', 'conversion_rate':'Conversión a contratación',
    'active':'En activo', 'resigned':'Bajas', 'resignation_rate':'Tasa de bajas',
    'average_days':'Promedio de días',
    **{f'retention_{n}_eligible':f'Base a {n} días' for n in WINDOWS},
    **{f'retention_{n}':f'Retención a {n} días' for n in WINDOWS},
}


def export(report):
    from xlsxwriter import Workbook
    output = BytesIO()
    with Workbook(output,{'in_memory':True,'strings_to_formulas':False,'strings_to_urls':False}) as book:
        sheet = book.add_worksheet('Rotación')
        sheet.write_row(0,0,['Nombre','Capacitación','Número','País','Inicio VE','Ingreso VE','Baja VE',
                             'Días','Etapa','Activo','Motivo','Origen','Reclutador','Instructor','Líder','7d','15d','30d'])
        for index,i in enumerate(report['items'],1):
            values = [i['full_name'],i['training_number'],i['number'],i['country'],
                      *(reviews.local(i[k]) for k in (*reviews.DATES,'resigned_at')),
                      i['days'],i['stage'],i['active'],i['resign_reason'],i['source'],i['recruiter_name'],
                      ', '.join(t['name'] for t in i['trainers']),i['lead_name'],
                      *(i[f'retention_{n}'] for n in WINDOWS)]
            for col,value in enumerate(values):
                if value is not None:
                    if isinstance(value,bool):
                        value = 'Sí' if value else 'No'
                    sheet.write_string(index,col,str(value))
        sheet.autofit()
        sheet = book.add_worksheet('Resumen')
        dimensions = dict(lead='Líder',recruiter='Reclutador',trainer='Instructor',source='Origen')
        sheet.write_row(0,0,[dimensions[report['group_by']],*MEASURES.values()])
        percent = book.add_format({'num_format':'0.0%'})
        for index,row in enumerate([dict(name='Total',**report['summary']),*report['breakdown']],1):
            sheet.write_string(index,0,row['name'] or '—')
            for col,key in enumerate(MEASURES,1):
                is_rate = key.endswith('_rate') or key in ('retention_7','retention_15','retention_30')
                if row[key] is None:
                    sheet.write_string(index,col,'—')
                else:
                    sheet.write_number(index,col,row[key],percent if is_rate else None)
        sheet.autofit()
        sheet = book.add_worksheet('Motivos de baja')
        sheet.write_row(0,0,['Motivo','Bajas'])
        for index,(reason,count) in enumerate(report['resignation_reasons'].items(),1):
            sheet.write_string(index,0,reason)
            sheet.write_number(index,1,count)
        sheet.autofit()
    return attachment(output,'rotacion.xlsx')
