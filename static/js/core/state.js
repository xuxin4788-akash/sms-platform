import { withToday } from './format.js';

export function language() {
    return document.documentElement.lang.startsWith('zh') ? 'zh' : 'es';
}

export const state = {
    user: null,
    currentPage: 'dashboard',
    dashboard: withToday({ userId: '', users: null, reportTz: 'local', hourlyDate: '' }),
    myAccount: withToday(),
    myTeam: withToday({ userId: '', tab: 'sms' }),
    allTeams: withToday(),
    userUsage: withToday(),
    contacts: { page: 1, perPage: 20, total: 0, totalPages: 0, search: '', groupId: '', remark: '',
      smsMin: '', smsMax: '', callsMin: '', callsMax: '', sort: 'calls_asc' },
    records: withToday({ page: 1, perPage: 20, total: 0, totalPages: 0, status: '', search: '' }),
    activity: withToday({ page: 1, perPage: 25, total: 0, kind: '', team: '', account: '', search: '' }),
    sendPhones: [],
    sendMode: 'manual',
};
