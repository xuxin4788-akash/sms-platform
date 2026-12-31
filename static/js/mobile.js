// Mobile native bridge for Capacitor Android app.
// When the app loads the remote server via server.url, window.Capacitor is
// injected by the native WebView and relative /api calls hit the same origin.
(function () {
    'use strict';

    function getPlugins() {
        var cap = window.Capacitor;
        if (cap && cap.Plugins) return cap.Plugins;
        if (window.capacitorExports && window.capacitorExports.Plugins) return window.capacitorExports.Plugins;
        return null;
    }

    function getContactsPlugin() {
        var plugins = getPlugins();
        return plugins ? (plugins.Contacts || plugins.ContactsX) : null;
    }

    function normalizeContacts(raw) {
        var list = [];
        (raw || []).forEach(function (c) {
            var name =
                (c && c.displayName) ||
                (c && c.name && (c.name.display || c.name.formatted ||
                    ((c.name.given || '') + ' ' + (c.name.family || '')).trim())) ||
                '';
            var phones = [];
            if (c) {
                if (Array.isArray(c.phones)) phones = c.phones;
                else if (Array.isArray(c.phoneNumbers)) phones = c.phoneNumbers;
            }
            var numbers = phones
                .map(function (p) {
                    if (typeof p === 'string') return p.trim();
                    return String(p && (p.number || p.phoneNumber || p.label) || '').trim();
                })
                .filter(Boolean);
            if (!numbers.length) return;
            numbers.forEach(function (phone) {
                list.push({ name: (name || phone).trim(), phone: phone, notes: '' });
            });
        });
        return list;
    }

    var nativeBridge = {
        platform: function () {
            var cap = window.Capacitor;
            if (cap && cap.getPlatform) return cap.getPlatform();
            if (cap) return 'android';
            return 'web';
        },
        isApp: function () {
            return this.platform() !== 'web';
        },
        isEmbedded: function () {
            try { return window.self !== window.top && !!window.parent; }
            catch (e) { return true; }
        },
        contactsAvailable: function () {
            return !!getContactsPlugin();
        },
        requestContactsPermission: async function () {
            var Contacts = getContactsPlugin();
            if (!Contacts) throw new Error('Puente de contactos no disponible');
            var perm;
            try {
                perm = await Contacts.checkPermissions();
            } catch (e) {
                perm = { contacts: 'prompt' };
            }
            var status = perm && (perm.contacts || perm.permission);
            if (status !== 'granted' && status !== 'limited') {
                var req = await Contacts.requestPermissions();
                status = req && (req.contacts || req.permission);
            }
            if (status !== 'granted' && status !== 'limited') {
                throw new Error('Permiso de contactos denegado');
            }
            return true;
        },
        getContacts: async function () {
            // 1) Native Capacitor bridge
            if (this.contactsAvailable()) {
                await this.requestContactsPermission();
                var Contacts = getContactsPlugin();
                var result = await Contacts.getContacts({
                    projection: { name: true, phones: true }
                });
                var contacts = normalizeContacts(result && result.contacts);
                if (!contacts.length) throw new Error('No se encontraron contactos con telefono');
                return contacts;
            }
            // 2) Embedded inside a native shell that proxies via postMessage
            if (this.isEmbedded()) {
                return await this.getContactsViaPostMessage();
            }
            // 3) Web Contact Picker API (Chrome on Android)
            if (navigator.contacts && navigator.contacts.select) {
                var props = ['name', 'tel'];
                if (navigator.contacts.getProperties) {
                    props = navigator.contacts.getProperties().filter(function (p) {
                        return p === 'name' || p === 'tel';
                    });
                }
                var selected = await navigator.contacts.select(props, { multiple: true });
                return (selected || []).map(function (c) {
                    var name = Array.isArray(c.name) ? (c.name[0] || '') : (c.name || '');
                    var tels = Array.isArray(c.tel) ? c.tel : (c.tel ? [c.tel] : []);
                    var phone = (tels.find(function (t) {
                        return t && t.replace(/\D/g, '').length >= 7;
                    }) || tels[0] || '').replace(/[\s\-()]/g, '');
                    return { name: name, phone: phone, notes: '' };
                }).filter(function (r) { return r.name && r.phone; });
            }
            throw new Error(
                'Tu dispositivo no permite leer contactos desde esta pagina. Usa la app Android o importa un CSV.'
            );
        },
        getFloatingPlugin: function () {
            var plugins = getPlugins();
            return plugins ? plugins.FloatingBubble : null;
        },
        canDrawOverlays: async function () {
            var p = this.getFloatingPlugin();
            if (!p) return false;
            try {
                var r = await p.canDrawOverlays();
                return !!(r && r.granted);
            } catch (e) { return false; }
        },
        requestOverlayPermission: async function () {
            var p = this.getFloatingPlugin();
            if (!p) return false;
            try {
                var r = await p.requestOverlayPermission();
                return !!(r && r.granted);
            } catch (e) { return false; }
        },
        requestAllBubblePermissions: async function () {
            var p = this.getFloatingPlugin();
            if (!p) return null;
            try { return await p.requestAllPermissions(); }
            catch (e) { return null; }
        },
        isIgnoringBatteryOptimizations: async function () {
            var p = this.getFloatingPlugin();
            if (!p) return true;
            try {
                var r = await p.isIgnoringBatteryOptimizations();
                return !!(r && r.ignoring);
            } catch (e) { return true; }
        },
        openOverlaySettings: async function () {
            var p = this.getFloatingPlugin();
            if (p) { try { await p.openOverlaySettings(); } catch (e) {} }
        },
        openBatterySettings: async function () {
            var p = this.getFloatingPlugin();
            if (p) { try { await p.openBatterySettings(); } catch (e) {} }
        },
        isBubbleRunning: async function () {
            var p = this.getFloatingPlugin();
            if (!p) return false;
            try {
                var r = await p.isRunning();
                return !!(r && r.running);
            } catch (e) { return false; }
        },
        echoBubble: async function () {
            var p = this.getFloatingPlugin();
            if (!p) return { ok: false, reason: 'plugin-unavailable' };
            try { return await p.echo({ value: 'ping' }); }
            catch (e) { return { ok: false, reason: String(e) }; }
        },
        diagnoseBubble: async function () {
            var p = this.getFloatingPlugin();
            if (!p) return { available: false, reason: 'plugin-unavailable' };
            try { return await p.diagnose(); }
            catch (e) { return { available: false, reason: String(e) }; }
        },
        startBubble: async function (serverUrl) {
            var p = this.getFloatingPlugin();
            if (!p) throw new Error('El widget flotante solo esta disponible en la app Android');
            return await p.start({ url: serverUrl || window.location.origin });
        },
        stopBubble: async function () {
            var p = this.getFloatingPlugin();
            if (p) { try { return await p.stop(); } catch (e) {} }
        },
        // Hide the in-app FAB when the native system bubble is running,
        // otherwise the user sees two floating buttons.
        syncInAppFab: async function () {
            var fab = document.getElementById('quick-sms-fab');
            if (!fab) return;
            if (!this.isApp()) { fab.style.display = ''; return; }
            var p = this.getFloatingPlugin();
            if (!p) { fab.style.display = ''; return; }
            try {
                var r = await p.isRunning();
                var running = !!(r && r.running);
                fab.style.display = running ? 'none' : '';
            } catch (e) {
                fab.style.display = '';
            }
        },
        closePanel: function () {
            try {
                if (window.AndroidBubble && typeof window.AndroidBubble.closePanel === 'function') {
                    window.AndroidBubble.closePanel();
                    return true;
                }
            } catch (e) {}
            return false;
        },
        isBubblePanel: function () {
            return !!(window.AndroidBubble && typeof window.AndroidBubble.closePanel === 'function');
        },
        getContactsViaPostMessage: function () {
            return new Promise(function (resolve, reject) {
                var requestId = 'sms_ct_' + Date.now() + '_' + Math.random().toString(36).slice(2);
                var timeout = setTimeout(function () {
                    window.removeEventListener('message', handler);
                    reject(new Error('Tiempo de espera agotado al leer contactos'));
                }, 60000);
                function handler(event) {
                    var data = event.data;
                    if (!data || data.type !== 'SMS_NATIVE_RESPONSE' || data.requestId !== requestId) return;
                    clearTimeout(timeout);
                    window.removeEventListener('message', handler);
                    if (data.error) reject(new Error(data.error));
                    else resolve(data.contacts || []);
                }
                window.addEventListener('message', handler);
                window.parent.postMessage(
                    { type: 'SMS_PICK_CONTACTS', requestId: requestId },
                    '*'
                );
            });
        }
    };

    // ---- Screen mode: orientation preference, report fullscreen, exports ----
    // Orientation and immersive mode need the native AppShell plugin (APK
    // builds after it was added); fullscreen also works in plain browsers.
    var ORIENT_KEY = 'sms_screen_orientation';
    var ORIENT_MODES = ['landscape', 'portrait', 'auto'];
    var EXPORT_CHUNK = 768 * 1024;
    var screenUser = null;
    var backListener = null;

    function tr(es, zh) {
        return typeof window.smsText === 'function' ? window.smsText(es, zh) : es;
    }
    function toast(message, type) {
        if (typeof window.showToast === 'function') window.showToast(message, type);
    }
    function shellPlugin() {
        var cap = window.Capacitor;
        if (cap && typeof cap.isPluginAvailable === 'function' && !cap.isPluginAvailable('AppShell')) return null;
        var plugins = getPlugins();
        return plugins && plugins.AppShell ? plugins.AppShell : null;
    }
    var updateBanner = null;
    var dismissedKey = 'sms_apk_update_dismissed';

    function refreshUpdateLabels() {
        if (!updateBanner) return;
        var zh = document.documentElement.lang.startsWith('zh');
        function label(es) { return zh ? window.panelLabels[es] : es; }
        updateBanner.querySelector('strong').textContent =
            label('Nueva versión disponible') + ' (v' + updateBanner.dataset.version + ')';
        updateBanner.querySelector('[data-download-update]').textContent = label('Descargar actualización');
        updateBanner.querySelector('[data-dismiss-update]').textContent = label('Más tarde');
    }

    async function openUpdate(url) {
        try {
            var plugin = shellPlugin();
            if (plugin && typeof plugin.openExternalUrl === 'function') {
                await plugin.openExternalUrl({ url: url });
                return;
            }
        } catch (e) { /* Older native bridges may reject unknown methods. */ }
        window.open(url, '_blank', 'noopener');
    }

    nativeBridge.checkAppUpdate = async function () {
        if (!nativeBridge.isApp()) return;
        var local = 1;
        try {
            var plugin = shellPlugin();
            if (plugin && typeof plugin.getAppVersion === 'function') {
                var info = await plugin.getAppVersion();
                if (Number.isSafeInteger(info.versionCode) && info.versionCode > 0) local = info.versionCode;
            }
        } catch (e) { /* APK 1.0 has no version method. */ }
        try {
            var response = await fetch('/api/app/android-version', { credentials: 'same-origin' });
            if (response.status !== 200) return;
            var remote = await response.json();
            var code = remote.version_code;
            if (!Number.isSafeInteger(code) || code <= local || updateBanner) return;
            var url = new URL(remote.download_url);
            if (url.protocol !== 'https:' || url.username || url.password ||
                !['github.com', 'objects.githubusercontent.com', 'pagoserve.com'].includes(url.hostname)) return;
            if (sessionStorage.getItem(dismissedKey) === String(code)) return;
            var bar = document.createElement('aside');
            bar.className = 'apk-update';
            bar.setAttribute('translate', 'no');
            bar.setAttribute('role', 'status');
            bar.dataset.version = remote.version_name || String(code);
            bar.innerHTML = '<strong></strong><button type="button" data-download-update></button>' +
                '<button type="button" data-dismiss-update></button>';
            bar.querySelector('[data-download-update]').onclick = function () { return openUpdate(url.href); };
            bar.querySelector('[data-dismiss-update]').onclick = function () {
                try { sessionStorage.setItem(dismissedKey, String(code)); } catch (e) {}
                bar.remove();
                updateBanner = null;
            };
            updateBanner = bar;
            refreshUpdateLabels();
            document.body.prepend(bar);
        } catch (e) { /* Update availability must never block login or work. */ }
    };

    function landscapeRole(user) {
        return !!user && (user.role === 'team_admin' || user.role === 'data_agent' || !!user.group_lead);
    }
    function orientationPref() {
        var value = null;
        try { value = localStorage.getItem(ORIENT_KEY); } catch (e) {}
        return ORIENT_MODES.indexOf(value) >= 0 ? value : 'landscape';
    }
    function orientationLabel(mode) {
        if (mode === 'portrait') return tr('Vertical', '竖屏');
        if (mode === 'auto') return tr('Automático', '自动');
        return tr('Horizontal', '横屏');
    }
    function renderScreenButtons() {
        var orient = document.getElementById('orientation-btn');
        if (orient) {
            var show = nativeBridge.isApp() && !!shellPlugin() && landscapeRole(screenUser);
            orient.hidden = !show;
            if (show) {
                var mode = orientationPref();
                orient.dataset.mode = mode;
                orient.querySelector('span').textContent = orientationLabel(mode);
                orient.title = tr('Orientación de pantalla', '屏幕方向') + ': ' + orientationLabel(mode);
            }
        }
        var full = document.getElementById('fullscreen-btn');
        if (full) {
            full.hidden = !screenUser;
            var label = tr('Pantalla completa', '全屏');
            full.querySelector('span').textContent = label;
            full.title = label;
        }
        var exit = document.getElementById('fullscreen-exit');
        if (exit) exit.querySelector('span').textContent = tr('Salir de pantalla completa', '退出全屏');
    }
    function applyOrientation() {
        var plugin = shellPlugin();
        var mode = landscapeRole(screenUser) ? orientationPref() : 'auto';
        if (plugin) plugin.setOrientation({ mode: mode }).catch(function () {});
        renderScreenButtons();
    }
    function isFullscreen() {
        return document.body.classList.contains('report-fullscreen');
    }
    function setFullscreen(on) {
        on = !!on;
        if (isFullscreen() === on) return;
        document.body.classList.toggle('report-fullscreen', on);
        if (on && typeof window.closeSidebar === 'function') window.closeSidebar();
        var exit = document.getElementById('fullscreen-exit');
        if (exit) exit.hidden = !on;
        var plugin = shellPlugin();
        if (nativeBridge.isApp()) {
            if (plugin) plugin.setImmersive({ enabled: on }).catch(function () {});
            // Hardware back leaves fullscreen first; the listener only exists
            // while fullscreen so Capacitor's default back handling is untouched.
            var plugins = getPlugins();
            var app = plugins && plugins.App;
            if (on && app && app.addListener && !backListener) {
                backListener = app.addListener('backButton', function () { setFullscreen(false); });
            } else if (!on && backListener) {
                Promise.resolve(backListener).then(function (h) { if (h && h.remove) h.remove(); });
                backListener = null;
            }
        } else if (on && document.documentElement.requestFullscreen && !document.fullscreenElement) {
            document.documentElement.requestFullscreen().catch(function () {});
        } else if (!on && document.fullscreenElement && document.exitFullscreen) {
            document.exitFullscreen().catch(function () {});
        }
    }

    function readBase64(blob) {
        return new Promise(function (resolve, reject) {
            var reader = new FileReader();
            reader.onload = function () {
                var text = String(reader.result || '');
                resolve(text.slice(text.indexOf(',') + 1));
            };
            reader.onerror = function () { reject(reader.error || new Error('read failed')); };
            reader.readAsDataURL(blob);
        });
    }

    nativeBridge.applyScreen = function (user) {
        screenUser = user || null;
        if (!screenUser) setFullscreen(false);
        applyOrientation();
    };
    nativeBridge.cycleOrientation = function () {
        var next = ORIENT_MODES[(ORIENT_MODES.indexOf(orientationPref()) + 1) % ORIENT_MODES.length];
        try { localStorage.setItem(ORIENT_KEY, next); } catch (e) {}
        applyOrientation();
        toast(tr('Orientación de pantalla', '屏幕方向') + ': ' + orientationLabel(next), 'info');
    };
    nativeBridge.toggleFullscreen = function (force) {
        setFullscreen(typeof force === 'boolean' ? force : !isFullscreen());
    };
    nativeBridge.saveFile = async function (blob, name) {
        var plugin = shellPlugin();
        if (!plugin) {
            throw new Error(tr('Actualiza la app Android para descargar archivos.', '请先更新安卓 App 再导出文件。'));
        }
        var begun = await plugin.fileBegin({ name: name || 'export', mime: blob.type || '' });
        var result;
        try {
            for (var offset = 0; offset < blob.size; offset += EXPORT_CHUNK) {
                var data = await readBase64(blob.slice(offset, offset + EXPORT_CHUNK));
                await plugin.fileAppend({ id: begun.id, data: data });
            }
            result = await plugin.fileFinish({ id: begun.id });
        } catch (err) {
            plugin.fileAbort({ id: begun.id }).catch(function () {});
            throw err;
        }
        toast(result && result.saved
            ? tr('Archivo guardado en ', '文件已保存到 ') + result.location
            : tr('Elige dónde guardar o compartir el archivo.', '请选择保存或分享文件的位置。'), 'success');
        return result;
    };

    // Android WebView silently drops <a download href="blob:..."> clicks, so
    // exports looked successful but saved nothing. Keep a reference to each
    // object URL's Blob (revoke may run synchronously right after click()) and
    // hand download clicks to the native plugin inside the app.
    var blobUrls = new Map();
    if (window.URL && typeof URL.createObjectURL === 'function') {
        var nativeCreate = URL.createObjectURL;
        var nativeRevoke = URL.revokeObjectURL;
        URL.createObjectURL = function (obj) {
            var url = nativeCreate.call(URL, obj);
            if (typeof Blob !== 'undefined' && obj instanceof Blob) blobUrls.set(url, obj);
            return url;
        };
        URL.revokeObjectURL = function (url) {
            blobUrls.delete(url);
            return nativeRevoke.call(URL, url);
        };
    }
    function interceptDownload(anchor) {
        if (!anchor || !anchor.hasAttribute || !anchor.hasAttribute('download') || !nativeBridge.isApp()) return false;
        var href = anchor.href || '';
        var local = /^(blob:|data:)/.test(href);
        if (!local) {
            try { if (new URL(href, location.href).origin !== location.origin) return false; }
            catch (e) { return false; }
        }
        var name = anchor.getAttribute('download') || href.split('?')[0].split('/').pop() || 'export';
        var blob = blobUrls.get(href);
        var source = blob ? Promise.resolve(blob) : fetch(href, { credentials: 'include' }).then(function (res) {
            if (!res.ok) throw new Error(tr('No se pudo descargar el archivo.', '文件下载失败。'));
            return res.blob();
        });
        source.then(function (b) { return nativeBridge.saveFile(b, name); })
            .catch(function (err) { toast((err && err.message) || String(err), 'error'); });
        return true;
    }
    if (typeof HTMLAnchorElement !== 'undefined') {
        var nativeClick = HTMLAnchorElement.prototype.click;
        HTMLAnchorElement.prototype.click = function () {
            if (interceptDownload(this)) return;
            return nativeClick.apply(this, arguments);
        };
    }
    document.addEventListener('click', function (event) {
        var anchor = event.target && event.target.closest ? event.target.closest('a[download]') : null;
        if (anchor && interceptDownload(anchor)) event.preventDefault();
    }, true);

    document.addEventListener('keydown', function (event) {
        if (event.key === 'Escape' && isFullscreen()) setFullscreen(false);
    });
    document.addEventListener('fullscreenchange', function () {
        if (!document.fullscreenElement && isFullscreen() && !nativeBridge.isApp()) setFullscreen(false);
    });
    document.addEventListener('change', function (event) {
        if (event.target && event.target.matches && event.target.matches('.language-picker')) {
            refreshUpdateLabels();
            setTimeout(renderScreenButtons, 0);
        }
    });

    window.MobileNative = nativeBridge;

    document.addEventListener('DOMContentLoaded', function () {
        nativeBridge.checkAppUpdate();
        if (nativeBridge.isApp() || nativeBridge.isEmbedded()) {
            document.documentElement.classList.add('native-app');
        }
    });
})();
