import { language } from './state.js';

export function smsText(es, zh) {
    return language() === 'zh' ? zh : es;
}
