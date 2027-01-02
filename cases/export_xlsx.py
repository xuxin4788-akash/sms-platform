"""Four-sheet performance workbook. Only generated expressions become formulas."""
from io import BytesIO
import re

import xlsxwriter

from xlsxwriter.utility import xl_col_to_name

from . import rules

M = 1_000_000
RATES = ('amount_recovery_rate', 'count_recovery_rate')


def cells(ws, n, values, start=0, fmt=None):
    for col, value in enumerate(values, start):
        if isinstance(value, (float, int)):
            ws.write_number(n-1, col, value, fmt)
        elif value is not None:
            ws.write_string(n-1, col, str(value), fmt)


def formula(ws, col, n, expr, cached, fmt=None):
    ws.write_formula(f'{col}{n}', '=' + expr, fmt, value=cached)


def aggregate(sheet, last, col, n, keys):
    def span(letter):
        return f'{sheet}!${letter}$2:${letter}${last}'
    if any(re.search(r'[*?~]|^[=<>]', str(v)) for _, _, v in keys):
        return 'SUMPRODUCT(' + '*'.join([f'({span(k)}={ref}{n})' for k, ref, _ in keys]+[span(col)]) + ')'
    return 'SUMIFS(' + span(col) + ''.join(f',{span(k)},{ref}{n}' for k, ref, _ in keys) + ')'


class Parameters:
    def __init__(self, ws, data, percent):
        self.ws, self.data, self.percent = ws, data, percent
        self.blocks = {}
        self.next = 2

    def block(self, row):
        day = row.get('work_date_ve', self.data['date_to'])
        special = 'work_date_ve' in row or self.data['date_from'] == day
        _, entry, _, cut = self.data['resolver'].resolve(day, row['bucket'], row['staff_country'], special)
        key = (row['rule_id'], row['bucket'], row['staff_country'], day if cut else '', cut)
        if key in self.blocks:
            return self.blocks[key]
        rows = []
        metric = entry['metric']
        scale = 10000 if metric in RATES else M if metric == 'collected_amount' else 1
        # Preserve the parameter row number even for tiers dropped by clipping.
        tagged = dict(entry, tiers=[dict(t, param=self.next+i) for i,t in enumerate(entry['tiers'])])
        effective = rules.apply_target_reduction(tagged, cut)
        self.blocks[key] = (rows, effective)
        for tier in entry['tiers']:
            n = self.next
            self.next += 1
            rows.append((n, tier))
            scenario = f'Especial {day} (-{cut/100:.2f}%)' if cut else 'Normal'
            cells(self.ws, n, [row['rule_name'], row['rule_version'], row['effective_from'], scenario,
                              row['bucket'], row['staff_country'], metric])
            cells(self.ws, n, [cut/10000], 7, self.percent)
            cells(self.ws, n, [tier['bonus_micros']/M, row['bonus_currency']], 14)
            if 'rate_bps' in tier:
                cells(self.ws, n, [tier['rate_bps']/10000], 16, self.percent)
            for side, src, dst, i in [('min','I','M',8), ('max','K','N',10)]:
                if tier[side] is None:
                    continue
                value = tier[side]
                fmt = self.percent if metric in RATES else None
                cells(self.ws, n, [value/scale], i, fmt)
                cells(self.ws, n, [tier[side+'_op']], i+1)
                if metric in RATES:
                    expr = f'ROUND({src}{n}-H{n},4)'
                    result = value-cut
                    if side == 'min':
                        expr, result = f'MAX(0,{expr})', max(0,result)
                else:
                    digits = 6 if scale == M else 0
                    expr = f'ROUNDDOWN(ROUND({src}{n}*(1-H{n}),{digits+4}),{digits})'
                    result = value*(10000-cut)//10000
                formula(self.ws, dst, n, expr, result/scale, fmt)
        return self.blocks[key]

    def bonus(self, ws, n, row, col):
        metric = row['metric']
        if not metric:
            formula(ws, col, n, '0', 0)
            return
        value = dict(collected_amount='K', collected_count='J', amount_recovery_rate='L',
                     count_recovery_rate='M')[metric]+str(n)
        pieces = []
        block, effective = self.block(row)
        for i, tier in block:
            def ref(c):
                return f'Reglas_bonos!${c}${i}'
            x = value
            if 'rate_bps' in tier and metric in RATES:
                x = f'IF({value}>1,1,{value})'
            tests = []
            if tier['min'] is not None:
                tests.append(f'IF(AND({ref("I")}>0,{ref("M")}=0),{x}>0,IF({ref("J")}=">",{x}>{ref("M")},{x}>={ref("M")}))')
            if tier['max'] is not None:
                tests.append(f'IF({ref("L")}="<",{x}<{ref("N")},{x}<={ref("N")})')
            award = ref('O')
            if 'rate_bps' in tier:
                award += f'+ROUNDDOWN(K{n}*{ref("Q")},6)'
            pieces.append((i, f'AND({",".join(tests)})', award))
        # First match wins even when integer scaling collapses two endpoints.
        # Keep large schedules well below Excel's formula size and depth limits.
        if len(pieces) <= 18:
            expr = '0'
            for _, condition, award in reversed(pieces):
                expr = f'IF({condition},{award},{expr})'
        else:
            number = row[rules.METRICS[metric]]
            if metric == 'collected_amount' and 'work_date_ve' in row:
                number = row['effective_collected_amount_micros']
            if metric == 'collected_count' and 'work_date_ve' in row:
                number = row['effective_collected_count']
            if effective.get('legacy') and metric in RATES:
                number = min(number, 10000)
            match = rules.match_tier(effective, number)
            ws.set_column(20, 19+len(pieces), None, None, {'hidden': True})
            for j, (i, condition, award) in enumerate(pieces):
                c = xl_col_to_name(20+j)
                if j:
                    prev = xl_col_to_name(19+j)
                    condition = f'AND({condition},SUM(U{n}:{prev}{n})=0)'
                # A signed or zero award must still consume the first match.
                formula(ws, c, n, f'IF({condition},1,0)', int(bool(match and match['param']==i)))
            terms = [f'IF({xl_col_to_name(20+j)}{n}=1,{award},0)' for j,(_,_,award) in enumerate(pieces)]
            expr = '+'.join(terms)
            if len(expr) > 8000:
                refs = []
                for j in range(0,len(terms),20):
                    c = xl_col_to_name(20+len(terms)+j//20)
                    ws.set_column(c+':'+c, None, None, {'hidden': True})
                    hit = match and match['param'] in [i for i,_,_ in pieces[j:j+20]]
                    formula(ws,c,n,'+'.join(terms[j:j+20]),row['bonus_micros']/M if hit else 0)
                    refs.append(f'{c}{n}')
                expr = '+'.join(refs)
        formula(ws, col, n, expr, row['bonus_micros']/M)


def workbook(data):
    buf = BytesIO()
    book = xlsxwriter.Workbook(buf, {'in_memory': True, 'strings_to_formulas': False, 'strings_to_urls': False})
    head = book.add_format({'bg_color':'#18475C','font_color':'white','bold':True})
    bold = book.add_format({'bold':True,'bg_color':'#D9EBF2'})
    percent = book.add_format({'num_format':'0.00%'})
    lead = data['group_by']=='lead'
    identity = ['ID Líder','Líder','Equipo'] if lead else ['Código','Gestor','Líder']

    def sheet(name, headers, start=1):
        ws = book.add_worksheet(name)
        ws.freeze_panes(start, 1)
        ws.set_column(0, len(headers)-1, 21)
        ws.set_row(start-1, 26)
        cells(ws, start, headers, fmt=head)
        return ws

    params = Parameters(sheet('Reglas_bonos', ['Regla','Versión','Vigencia desde','Escenario','Etapa','País',
        'Métrica','Reducción meta','Meta mín. original','Op. mín.','Meta máx. original','Op. máx.',
        'Meta mín. efectiva','Meta máx. efectiva','Bono','Moneda','Tasa bono']), data, percent)
    src = sheet('Origen', ['Fecha (VE)', *identity,'Cuenta de trabajo','Ref. original','Etapa / Tramo',
        'Tramo original (archivo)','País','Origen','Archivo / Lote','Casos asignados','Importe asignado',
        'Seguimiento','Pagos originales','Monto original','Prórrogas','Monto prórroga','Incluye prórrogas',
        'Pagos efectivos','Monto efectivo','Tasa archivo','Moneda cartera'])
    common = [*identity,'Etapa / Tramo','País','Casos asignados','Importe asignado','Seguimiento',
              'Pagos efectivos','Monto efectivo','Tasa monto','Tasa cant.','Bono diario','Moneda']
    daily = sheet('Diario', ['Fecha (VE)',*common,'Regla','Versión','Vigencia desde','Reducción meta'])
    summary = sheet('Resumen', ['Tipo', *common[:-2], 'Bono diario acumulado','Moneda','Bono estimado'], 5)
    client = data['client']
    cells(summary,1,[client['code'],client['name'],client['currency'],data['date_from'],data['date_to'],data['stage_source']],fmt=bold)
    cells(summary,2,['Reglas vigentes', ' / '.join(r['name']+' v'+str(r['version'])+' '+r['effective_from'] for r in data['active_rules'])])
    cells(summary,3,['Días especiales',' / '.join(f"{x['work_date_ve']} {x['bucket'] or '*'} -{x['reduction_bps']/100:.2f}%" for x in data['applied_overrides'])])
    cells(summary,4,['Bono estimado','Regla al cierre del intervalo. Ajuste de meta solo para consultas de un día.'])

    def who(r):
        return [r['lead_id'], r['lead_name'], ''] if lead else [r['staff_number'] or r['key'],r['staff_name'],r['lead_name']]

    for n,r in enumerate(data['sources'],2):
        cells(src,n,[r['day'],*who(r),r['account_username'],r['raw_agent_ref'],r['bucket'],r['raw_bucket'],
            r['staff_country'],r['source_kind'],r['batch_filename'],r['assigned_count'],r['assigned_amount_micros']/M,
            r['followed_count'],r['collected_count'],r['collected_amount_micros']/M,r['extension_count'],
            r['extension_amount_micros']/M,'Sí' if r['include_extensions'] else 'No'])
        for col,a,b,f,scale in [('T','O','Q','count',1),('U','P','R','amount_micros',M)]:
            formula(src,col,n,f'IF(S{n}="Sí",{a}{n}+{b}{n},{a}{n})',r['effective_collected_'+f]/scale)
        if r['reported_rate_bps'] is not None:
            cells(src,n,[r['reported_rate_bps']/10000],21,percent)
        cells(src,n,[r['currency']],22)

    def rates(ws,n,r):
        for col,a,b,key in [('L','K','H','recovery_rate_bps'),('M','J','G','count_recovery_rate_bps')]:
            formula(ws,col,n,f'IF({b}{n}>0,ROUNDDOWN(ROUND({a}{n}/{b}{n},10),4),0)',r[key]/10000,percent)

    fields = ['assigned_count','assigned_amount_micros','followed_count','effective_collected_count',
              'effective_collected_amount_micros','daily_bonus_micros']
    def metrics(ws,n,r,person):
        is_day = ws is daily
        keys = [('B','B',who(person)[0]), ('G' if is_day else 'E','E',r['bucket'])]
        if is_day:
            keys.append(('A','A',r['work_date_ve']))
        origin,last,cols = ('Origen',len(data['sources'])+1,'LMNTU') if is_day else ('Diario',len(data['daily'])+1,'GHIJKN')
        for col,ref,f in zip('GHIJKN',cols,fields):
            formula(ws,col,n,aggregate(origin,last,ref,n,keys),r[f]/(M if f.endswith('micros') else 1))
        rates(ws,n,r)
        params.bonus(ws,n,r,'N' if is_day else 'P')
        cells(ws,n,[r['bonus_currency']],14)

    last = len(data['daily'])+1
    for n,r in enumerate(data['daily'],2):
        cells(daily,n,[r['work_date_ve'],*who(r),r['bucket'],r['staff_country']])
        metrics(daily,n,r,r)
        cells(daily,n,[r['rule_name'],r['rule_version'],r['effective_from']],15)
        cells(daily,n,[r['reduction_bps']/10000],18,percent)
    if last>1:
        daily.autofilter(0,0,last-1,18)
    n=6
    for item in data['items']:
        start=n
        for r in item['buckets']:
            cells(summary,n,['Etapa',*who(item),r['bucket'],r['staff_country']])
            metrics(summary,n,r,item)
            n+=1
        if n-start>1:
            cells(summary,n,['Subtotal',*who(item)],fmt=bold)
            for col,f in zip('GHIJKNP',fields+['bonus_micros']):
                formula(summary,col,n,f'SUM({col}{start}:{col}{n-1})',sum(b[f] for b in item['buckets'])/(M if f.endswith('micros') else 1),bold)
            rates(summary,n,item)
            cells(summary,n,[item['bonus_currency']],14,bold)
            n+=1
    if n>6:
        total=data['summary']
        cells(summary,n,['Total'],fmt=bold)
        for col,f in zip('GHIJK',fields):
            value=sum(b[f] for item in data['items'] for b in item['buckets'])
            formula(summary,col,n,f'SUMIFS({col}6:{col}{n-1},A6:A{n-1},"Etapa")',value/(M if f.endswith('micros') else 1),bold)
        rates(summary,n,total)
    for ws,start,end,cols in [(daily,2,last,'N'),(summary,6,n-1,'NP')]:
        for offset,code in enumerate(('USDT','BOB'),2):
            line=end+offset
            cells(ws,line,['Total'],fmt=bold)
            cells(ws,line,[code],14,bold)
            for col in cols:
                key=('daily_' if col=='N' else '')+'bonus_'+code.lower()+'_micros'
                expr=f'SUMIFS({col}{start}:{col}{end},O{start}:O{end},O{line}'+(f',A6:A{end},"Etapa"' if ws is summary else '')+')'
                formula(ws,col,line,expr if end>=start else '0',data['summary'].get(key,0)/M,bold)
    book.close()
    return buf.getvalue()
