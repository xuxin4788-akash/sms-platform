import { state } from './state.js';

// The legacy shell owns the login UI and work-shift dialog.
let session;
export function configureApi(callbacks) {
    session = callbacks;
}

export async function api(url, options = {}) {
    const headers = new Headers(options.headers);
    const config = { credentials: 'include', ...options, headers };
    if (config.body instanceof FormData) {
        headers.delete('Content-Type');
    } else {
        if (!headers.has('Content-Type')) headers.set('Content-Type', 'application/json');
        if (config.body && typeof config.body === 'object') config.body = JSON.stringify(config.body);
    }
    if (state.user?.id && !headers.has('X-Work-User') && String(url).startsWith('/api/')) {
        headers.set('X-Work-User', String(state.user.id));
    }
    const res = await fetch(url, config);
    let data = {};
    try { data = await res.json(); } catch (e) { data = {}; }
    if (res.status===409 && data.impersonation_ended) {
        const message='Cuenta no disponible';
        window.alert(window.panelText?.(message) || message);
        window.returnToAdmin();
        throw new Error(message);
    }
    if (res.status === 401) {
        session.expired(data.error);
        throw new Error(data.error || 'Sesion expirada');
    }
    if (res.status===403 && (data.shift_required || data.watch_disabled)) {
        if (data.watch_disabled || !state.user?.work_watch) location.reload();
        else if (!document.getElementById('shift-required')) {
            state.user.work_phase=data.phase;
            session.requireShift(state.user);
        }
    }
    if (!res.ok) {
        var detail = (data && data.error) || (data && data.message) || 'Error en la solicitud';
        const error = new Error('HTTP ' + res.status + ': ' + detail);
        if (Array.isArray(data?.errors)) error.rows = data.errors;
        if (headers.get('X-Report-Refresh')) error.syncState = res.headers.get('X-Report-Sync');
        throw error;
    }
    if (headers.get('X-Report-Refresh')) {
        data.syncState = res.headers.get('X-Report-Sync');
        data.readTime = res.headers.get('Date');
        data.syncFinished = Number(res.headers.get('X-Report-Finished'));
    }
    if (url==='/api/auth/me') session.schedule(data.user);
    return data;
}
