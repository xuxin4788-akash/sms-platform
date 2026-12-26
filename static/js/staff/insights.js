import {downloadSheet} from '../core/spreadsheet.js';
import {names,questions} from './application.js';

const dimensions={lead:'Líder',recruiter:'Reclutador',trainer:'Instructor',source:'Origen'};
const measures={trained:'Capacitados',training_failed:'Descartados en capacitación',passed:'Capacitación aprobada',
    pass_rate:'Tasa de aprobación',confirmed:'Contratados',conversion_rate:'Conversión a contratación',
    active:'En activo',resigned:'Bajas',resignation_rate:'Tasa de bajas',average_days:'Promedio de días',
    retention_7:'Retención a 7 días',retention_15:'Retención a 15 días',retention_30:'Retención a 30 días'};
const rate=n=>n==null?'—':(100*n).toFixed(1)+'%';
const metric=(r,k)=>k.endsWith('_rate')||k.startsWith('retention_')?rate(r[k]):
    k==='average_days'?r[k]?.toFixed(1)??'—':Number(r[k]);
const table=(headers,rows)=>`<div class="roster-scroll"><table><thead><tr>${headers.map(h=>`<th>${h}</th>`).join('')}</tr></thead>
    <tbody>${rows.map(row=>`<tr>${row.map(value=>`<td>${value}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`;

export async function insights({area,tab,viewer,request,handle,stages,plain,esc,stamp,inspect}){
    const archive=tab==='archive', path=archive?'candidates/archive':'retention-summary';
    const [initial,teams]=await Promise.all([request(path),viewer.role==='admin'?request('targets'):null]);
    const items=initial.items;
    const select=(key,title,values,all=true)=>`<label><span>${title}</span><select name="${key}">
        ${all?'<option value="">Todos</option>':''}${Array.from(values,([id,name])=>
            `<option value="${esc(id).replaceAll('"','&quot;')}" ${(key.endsWith('_id')||key==='source')?'translate="no"':''}>${esc(name)}</option>`).join('')}</select></label>`;
    const people=k=>select(k+'_id',dimensions[k],new Map(items.filter(i=>i[k+'_id']).map(i=>[i[k+'_id'],i[k+'_name']])));
    area.innerHTML=`<form class="hire-actions insight-filters">
        ${teams?select('team_id','Equipo',teams.teams.map(t=>[t.id,t.username])):''}
        ${archive?select('stage','Etapa actual',[['rejected','Descartados'],['active','En proceso'],['confirmed','Contratados']])+
            select('source','Origen',new Map(items.filter(i=>i.source).map(i=>[i.source,i.source]))):
            select('status','Estado',[['active','En activo'],['resigned','Bajas'],['training_failed','Descartados en capacitación']])+
            people('lead')+select('trainer_id','Instructor',new Map(items.flatMap(i=>i.trainers.map(t=>[t.id,t.name]))))}
        ${viewer.role==='hr_recruiter'?'':people('recruiter')}
        ${select('country','País',[['ve','Venezuela'],['bo','Bolivia']])}
        <label>Desde<input type="date" name="date_from"></label><label>Hasta<input type="date" name="date_to"></label>
        ${archive?'<label>Buscar<input name="q" type="search"></label>':select('group_by','Agrupar por',Object.entries(dimensions),false)}
        <button class="primary">Consultar</button>
        ${archive?'<button type="button" data-rejected>Solo descartados</button>':'<button type="button" data-download>Exportar Excel</button>'}
        </form><div data-results></div>`;
    const form=area.querySelector('form'), results=area.querySelector('[data-results]');
    const stage=k=>esc(stages[k]||'—');
    const answer=(p,k)=>k in questions?(p[k]==null?'—':p[k]?'Sí':'No'):plain(p[k]||'—');
    function archiveView(data){
        return table(['Origen','Postulaciones','Descartados','Contratados','Tasa de descarte'],
            data.summary_by_source.map(r=>[plain(r.source||'—'),r.total,r.rejected,r.confirmed,rate(r.rejection_rate)]))+
            '<h2>Postulantes y origen</h2>'+table(['Nombre','País','Origen','Reclutador','Etapa actual','Etapa de descarte','Motivo','Postulación (VE)'],
                data.items.map(i=>[`<details><summary>${plain(i.full_name)}</summary><dl>${Object.keys(names).filter(k=>k in i)
                    .map(k=>`<dt>${names[k]}</dt><dd>${answer(i,k)}</dd>`).join('')}
                    <dt>Etiqueta</dt><dd>${plain(i.invite_label)}</dd>
                    <dt>Código de capacitación</dt><dd>${plain(i.training_number)} · ${stamp(i.training_issued_at)}</dd>
                    <dt>Número de empleado</dt><dd>${plain(i.number)} · ${stamp(i.confirmed_at)}</dd>
                    <dt>Descarte (VE)</dt><dd>${stamp(i.rejected_at)}</dd></dl>
                    ${viewer.role==='team_admin' && i.stage!=='confirmed'?`<button data-candidate="${esc(i.id)}">Ver adjuntos</button>`:''}</details>`,
                    plain(i.country.toUpperCase()),plain(i.source),plain(i.recruiter_name),stage(i.stage),stage(i.rejected_stage),
                    plain(i.reject_reason),stamp(i.created_at)]));
    }
    function retentionView(data){
        const keys=Object.keys(measures);
        return `<div class="insight-cards">${keys.map(k=>`<div><span>${measures[k]}</span><b>${metric(data.summary,k)}</b></div>`).join('')}</div>`+
            table([dimensions[data.group_by],...Object.values(measures)],data.breakdown.map(r=>
                [plain(r.name||'—'),...keys.map(k=>metric(r,k))]))+
            '<h2>Motivos de baja</h2>'+table(['Motivo','Bajas'],Object.entries(data.resignation_reasons).map(([name,n])=>[plain(name),n]))+
            '<h2>Rotación post-capacitación</h2>'+table(['Nombre','Código de capacitación','Número de empleado','Estado',
                'Inicio de capacitación (VE)','Fecha de contratación (VE)','Baja (VE)','Días','Motivo','Origen','Reclutador','Instructor','Líder'],
                data.items.map(i=>[plain(i.full_name),plain(i.training_number),plain(i.number),
                    i.resigned?'Bajas':i.active?'En activo':i.stage==='confirmed'?'Inactivo':stage(i.stage),
                    stamp(i.training_issued_at),stamp(i.confirmed_at),stamp(i.resigned_at),plain(i.days),plain(i.resign_reason),
                    plain(i.source),plain(i.recruiter_name),plain(i.trainers.map(t=>t.name).join(', ')||'—'),plain(i.lead_name)]));
    }
    let applied='';
    function render(data){
        results.innerHTML=data.items.length?(archive?archiveView(data):retentionView(data)):'<p>Sin resultados</p>';
        if(archive)handle('[data-candidate]',d=>inspect(d.candidate));
    }
    render(initial);
    handle('form',async filters=>{
        const query=new URLSearchParams(Object.entries(filters).filter(([,v])=>v)).toString();
        const result=await request(path+'?'+query);
        render(result);
        applied=query;
    });
    handle('[data-rejected]',()=>{form.elements.stage.value='rejected';form.requestSubmit();});
    handle('[data-download]',()=>downloadSheet('/api/staff/'+path+'?export=1&'+applied,'rotacion.xlsx'));
}
