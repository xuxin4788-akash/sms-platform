import { state } from '../core/state.js';
import { escapeHtml } from '../core/format.js';

function voiceAdminView() {
    return state.user && state.user.role === 'admin';
}

function voiceAccountView() {
    return voiceAdminView() || ['data_agent','trainer'].includes(state.user?.role);
}

function voiceReportUrl(route, st, params) {
    var qs = new URLSearchParams(params);
    if (voiceAccountView()) {
        if (st.teamId) qs.set('team_id', st.teamId);
        if (st.accountId) qs.set('account_id', st.accountId);
    }
    return (['data_agent','trainer'].includes(state.user?.role) ? '/api/agent/voice/' : voiceAdminView() ? '/api/admin/voice/' : '/api/voice/') + route + '?' + qs.toString();
}

function resetVoiceAccounts(st) {
    st.teamId = st.accountId = '';
}

function changeVoiceAccount(key, field, value) {
    var st = state[key];
    st[field] = value;
    if (field === 'teamId') st.accountId = '';
    if (key === 'voiceCdr') st.page = 1;
    var render = {voiceCdr: globalThis.renderVoiceCdr, voiceCdrStats: globalThis.renderVoiceCdrStats,
                  voiceSummary: globalThis.renderExtensionStats}[key];
    render(document.getElementById('page-content'));
}

function voiceSourceNotice(data) {
    if (['data_agent','trainer'].includes(state.user?.role)) return '<div class="alert alert-info">Solo agentes asignados · Infinity · ' +
        escapeHtml(data.through_ve || '') + ' VE · 仅显示已授权且通话时归属明确的话单 · ' +
        (state.user.permissions.includes('agent-report') ? '<a href="#/agent-report">Resumen de agentes</a>' : '') + '</div>';
    if (data.report_source === 'historical') return '<div class="alert alert-warning">归档开始前的 GetBill 数据，无历史绑定快照。</div>';
    if (data.report_source !== 'archive') return '';
    return '<div class="alert alert-' + (data.partial ? 'warning' : 'info') + '">Infinity 归档 · 已同步至 ' +
        escapeHtml(data.through_ve) + '（委内瑞拉时间，不含该秒）' +
        (data.partial ? '。仅统计已同步部分。' : '') + '</div>';
}

function voiceAccountFilters(data, key) {
    if (!voiceAccountView()) return '';
    function select(field, label, choices) {
        var selected = state[key][field] || '';
        var options = Object.entries(choices || {}).sort(function(a, b) {
            return a[1].localeCompare(b[1]);
        });
        if (selected && !options.some(function(pair) { return pair[0] === selected; })) {
            options.push([selected, '当前选择无记录']);
        }
        return '<select class="form-control" aria-label="' + label + '" style="max-width:180px;" onchange="changeVoiceAccount(\'' +
            key + '\',\'' + field + '\',this.value)"><option value="">' + label + '：全部</option>' +
            options.map(function(pair) {
                return '<option value="' + escapeHtml(pair[0]) + '"' + (selected === pair[0] ? ' selected' : '') + '>' +
                    escapeHtml(pair[1]) + '</option>';
            }).join('') + '</select>';
    }
    return select('teamId', '所属团队', data.teams) + select('accountId', '员工账户', data.accounts) +
        '<span class="text-secondary text-sm">按通话开始时的绑定快照显示，换绑分行统计，无快照不推断归属</span>';
}

function voiceAccountCells(row) {
    if (!voiceAccountView()) return '';
    return '<td>' + escapeHtml(row.team || '—') + '</td><td>' +
        escapeHtml(row.account || (row.binding === 'conflict' ? '绑定冲突' : row.binding === 'unknown' ? '无历史快照' : '未匹配')) + '</td>';
}

export { changeVoiceAccount, resetVoiceAccounts, voiceAccountCells, voiceAccountFilters, voiceAccountView, voiceAdminView, voiceReportUrl, voiceSourceNotice };
