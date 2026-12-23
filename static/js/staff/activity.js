import {escapeHtml} from '../core/format.js';

export function activity(p){
    const scope=p.report_link_scope;
    if(!scope)return '';
    const link=(ids,start,end,label)=>{
        const query=new URLSearchParams({accounts:ids.join(','),start,end,team:scope.team_name,
            staff:[p.number||p.training_number,p.full_name].filter(Boolean).join(' · ')});
        return `<a class="download" href="/panel#/agent-report?${escapeHtml(query.toString())}">${label}</a>`;
    };
    return `<h3>Historial de actividad</h3><div class="hire-list">${scope.account_ids.length?
        link(scope.account_ids,scope.start_date,scope.end_date,'Ver todas las cuentas')+
        p.binding_history.map(b=>link([b.account_id],b.start_date,b.end_date,
            `<span translate="no">${escapeHtml(b.username)} · ${b.start_date} – ${b.end_date}</span>`)).join(''):
        '<small>Sin cuentas vinculadas</small>'}</div>`;
}
