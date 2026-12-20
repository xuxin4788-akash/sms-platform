// Business timezone: the operations team is Venezuela-based. All displayed
// timestamps render in America/Caracas (UTC-4, no DST) regardless of the
// visitor's browser timezone. Stored values are naive UTC (ISO strings).
export const APP_TZ = 'America/Caracas';

// Fecha local de negocio (Venezuela) en formato YYYY-MM-DD; no depende de la
// zona horaria del navegador.
export function todayLocalStr() {
    try {
        const parts = new Intl.DateTimeFormat('en-CA', {
            timeZone: APP_TZ, year: 'numeric', month: '2-digit', day: '2-digit'
        }).formatToParts(new Date());
        const values = Object.fromEntries(parts.map(p => [p.type, p.value]));
        return values.year + '-' + values.month + '-' + values.day;
    } catch (e) {
        return new Date(Date.now() - 4 * 3600000).toISOString().slice(0, 10);
    }
}

// Untouched filters follow midnight in Caracas, even in a long-lived tab.
// Editing either boundary pins both so a manual range never moves overnight.
export function withToday(filters = {}, includeTime = false) {
    const start = () => todayLocalStr() + (includeTime ? ' 00:00:00' : '');
    const end = () => todayLocalStr() + (includeTime ? ' 23:59:59' : '');
    let from, to;
    return {
        ...filters,
        get dateFrom() { return from === undefined ? start() : from; },
        get dateTo() { return to === undefined ? end() : to; },
        set dateFrom(value) { if (to === undefined) to = end(); from = value; },
        set dateTo(value) { if (from === undefined) from = start(); to = value; }
    };
}

export function escapeHtml(str) {
    if (!str) return '';
    const div = document.createElement('div');
    div.textContent = str;
    return div.innerHTML;
}

export function appTodayStr() { return todayLocalStr(); }

export function parseAppDate(dateStr) {
    if (!dateStr) return null;
    if (dateStr instanceof Date) return dateStr;
    var raw = String(dateStr).trim();
    if (!raw) return null;
    if (/^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}/.test(raw)) {
        raw = raw.replace(' ', 'T');
        if (!/[zZ]|[+-]\d{2}:?\d{2}$/.test(raw)) raw += 'Z';
    }
    var d = new Date(raw);
    return isNaN(d.getTime()) ? null : d;
}

export function formatDate(dateStr) {
    var d = parseAppDate(dateStr);
    if (!d) return '-';
    try {
        return d.toLocaleDateString('es-ES', { day: '2-digit', month: '2-digit', year: 'numeric', hour: '2-digit', minute: '2-digit', timeZone: APP_TZ });
    } catch { return dateStr; }
}

export function voiceCdrClock(sec) {
    var s = Number(sec) || 0;
    var h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), s2 = s % 60;
    function p(n) { return (n < 10 ? '0' : '') + n; }
    return p(h) + ':' + p(m) + ':' + p(s2);
}
