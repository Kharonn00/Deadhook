// Lightweight shared client behavior for public, auth, tools, and legal DeadHook pages.
// Keeps authenticated dashboard drawers/command palette out of public bundles.

(function () {
    const originalFetch = window.fetch;
    window.fetch = async function (url, options = {}) {
        const opts = options || {};
        const rawUrl = (url instanceof Request) ? url.url : String(url);
        let isSameOrigin = false;
        try {
            isSameOrigin = new URL(rawUrl, window.location.origin).origin === window.location.origin;
        } catch (_) {
            isSameOrigin = false;
        }
        const nextOptions = Object.assign({}, opts);
        if (isSameOrigin) {
            const headers = new Headers(opts.headers || (url instanceof Request ? url.headers : undefined));
            if (!headers.has('X-Requested-With')) {
                headers.set('X-Requested-With', 'XMLHttpRequest');
            }
            nextOptions.headers = headers;
        }
        return originalFetch(url, nextOptions);
    };
})();

function _coreT(key, vars, fallback) {
    if (typeof window !== 'undefined' && typeof window.dhT === 'function') {
        return window.dhT(key, vars, fallback);
    }
    if (typeof fallback !== 'string') return String(key || '');
    if (!vars || typeof vars !== 'object') return fallback;
    return fallback.replace(/\{([a-zA-Z0-9_]+)\}/g, (match, name) => (
        Object.prototype.hasOwnProperty.call(vars, name) && vars[name] !== undefined && vars[name] !== null
            ? String(vars[name])
            : match
    ));
}

function _localizeFieldName(field) {
    if (!field) return '';
    const errKey = `errors.fields.${field}`;
    const errVal = _coreT(errKey, null, errKey);
    if (errVal !== errKey) return errVal;
    const pubKey = `client_public.fields.${field}`;
    const pubVal = _coreT(pubKey, null, pubKey);
    if (pubVal !== pubKey) return pubVal;
    return field;
}

function extractErrorMessage(data, fallback = _coreT('client_public.core.request_failed', null, 'Request failed.')) {
    if (data === null || data === undefined) return fallback;
    if (typeof data === 'string') return data.trim() || fallback;
    if (typeof data === 'object') {
        if (Array.isArray(data)) return extractErrorMessage({ detail: data }, fallback);
        const detail = (data.detail !== undefined && data.detail !== null)
            ? data.detail
            : ((data.error !== undefined && data.error !== null) ? data.error : data.message);
        if (typeof detail === 'string') return detail.trim() || fallback;
        if (Array.isArray(detail)) {
            const wrappers = new Set(['body', 'query', 'path', 'header', 'cookie']);
            const parts = [];
            const seen = new Set();
            for (const item of detail) {
                let entry = '';
                if (typeof item === 'string') entry = item.trim();
                else if (item && typeof item === 'object') {
                    const rawMsg = typeof item.msg === 'string' ? item.msg.trim() : (typeof item.message === 'string' ? item.message.trim() : '');
                    if (!rawMsg) continue;
                    let cleanMsg = rawMsg.replace(/^Value error,\s*/i, '');
                    if (window.DeadHookI18n && item.type === 'string_too_short' && item.ctx && item.ctx.min_length !== undefined) {
                        cleanMsg = _coreT('client_public.validation.string_too_short', { min: item.ctx.min_length }, cleanMsg);
                    } else if (window.DeadHookI18n && item.type === 'string_pattern_mismatch') {
                        cleanMsg = _coreT('client_public.validation.string_pattern_mismatch', null, cleanMsg);
                    }
                    const rawLoc = Array.isArray(item.loc) ? item.loc.map((seg) => String(seg)) : [];
                    const locParts = (rawLoc.length > 0 && wrappers.has(rawLoc[0])) ? rawLoc.slice(1) : rawLoc;
                    const field = _localizeFieldName(locParts.join('.'));
                    entry = field ? `${field}: ${cleanMsg}` : cleanMsg;
                }
                if (entry && !seen.has(entry)) {
                    seen.add(entry);
                    parts.push(entry);
                }
            }
            if (parts.length > 0) return parts.join(' ');
        }
    }
    return fallback;
}

async function readApiError(res, fallback = _coreT('client_public.core.request_failed', null, 'Request failed.')) {
    try {
        const raw = await res.text();
        if (!raw) return fallback;
        try {
            return extractErrorMessage(JSON.parse(raw), fallback);
        } catch (_) {
            return raw.trim() || fallback;
        }
    } catch (_) {
        return fallback;
    }
}

let toastTimer = null;
function showToast(message, type = 'success') {
    const toast = document.getElementById('toast');
    if (!toast) return;
    const prefix = type === 'error'
        ? _coreT('client_public.core.toast_err_prefix', null, '[ERR] ')
        : _coreT('client_public.core.toast_ok_prefix', null, '[OK] ');
    toast.textContent = prefix + message;
    toast.className = 'dh-hud-toast';
    toast.style.borderColor = type === 'error' ? 'rgba(244, 63, 94, 0.55)' : 'rgba(34, 211, 238, 0.45)';
    toast.style.color = type === 'error' ? '#FECDD3' : '#A5F3FC';
    toast.classList.remove('translate-y-20', 'opacity-0', 'pointer-events-none');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
        toast.classList.add('translate-y-20', 'opacity-0', 'pointer-events-none');
    }, 3200);
}

async function copyToClipboard(text, btnElement = null) {
    try {
        await navigator.clipboard.writeText(text);
        showToast(_coreT('client_public.core.copied', null, 'Copied to clipboard'));
        if (btnElement) {
            if (btnElement._copyTimer) {
                clearTimeout(btnElement._copyTimer);
                btnElement._copyTimer = null;
            }
            if (!Object.prototype.hasOwnProperty.call(btnElement.dataset, 'copyOrigText')) {
                btnElement.dataset.copyOrigText = btnElement.textContent;
            }
            const rect = btnElement.getBoundingClientRect();
            if (rect.width > 0 && !btnElement.classList.contains('dh-sim-copyable')) {
                btnElement.style.minInlineSize = `${Math.ceil(rect.width)}px`;
            }
            btnElement.textContent = _coreT('client_public.core.btn_copied', null, '[COPIED]');
            btnElement.classList.remove('dh-copy-success');
            void btnElement.offsetWidth;
            btnElement.classList.add('dh-copy-success');
            btnElement._copyTimer = setTimeout(() => {
                if (Object.prototype.hasOwnProperty.call(btnElement.dataset, 'copyOrigText')) {
                    btnElement.textContent = btnElement.dataset.copyOrigText;
                    delete btnElement.dataset.copyOrigText;
                }
                btnElement.style.minInlineSize = '';
                btnElement.classList.remove('dh-copy-success');
                btnElement._copyTimer = null;
            }, 1200);
        }
    } catch (_) {
        showToast(_coreT('client_public.core.copy_failed', null, 'Failed to copy'), 'error');
    }
}

const _scrambleFrames = new WeakMap();
function scramble(el, targetText, durationMs = 260) {
    if (!el || typeof targetText !== 'string') return;
    const prevRaf = _scrambleFrames.get(el);
    if (prevRaf) {
        cancelAnimationFrame(prevRaf);
        _scrambleFrames.delete(el);
    }
    const canonical = el.dataset.scrambleTarget || targetText;
    el.dataset.scrambleTarget = canonical;
    if (window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
        el.textContent = canonical;
        return;
    }
    const glyphs = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789/_-';
    const start = performance.now();
    const len = canonical.length;
    function frame(now) {
        const progress = Math.min(1, (now - start) / durationMs);
        const locked = Math.floor(progress * len);
        let out = '';
        for (let i = 0; i < len; i++) {
            const ch = canonical[i];
            if (i < locked || ch === ' ' || ch === '.' || ch === ':') out += ch;
            else out += glyphs[Math.floor(Math.random() * glyphs.length)];
        }
        el.textContent = out;
        if (progress < 1) {
            _scrambleFrames.set(el, requestAnimationFrame(frame));
        } else {
            _scrambleFrames.delete(el);
            el.textContent = canonical;
        }
    }
    _scrambleFrames.set(el, requestAnimationFrame(frame));
}

function sanitizeNextPath(rawNext, fallback = '/dashboard') {
    if (typeof rawNext !== 'string' || !rawNext) return fallback;
    const candidate = rawNext.trim();
    if (!candidate) return fallback;
    if (/[\x00-\x1f\x7f\\]/.test(candidate)) return fallback;
    try {
        if (/[\x00-\x1f\x7f\\]/.test(decodeURIComponent(candidate))) return fallback;
    } catch (_) {
        return fallback;
    }
    if (!candidate.startsWith('/') || candidate.startsWith('//')) return fallback;
    try {
        const parsed = new URL(candidate, window.location.origin);
        if (parsed.origin !== window.location.origin) return fallback;
        if (!parsed.pathname.startsWith('/') || parsed.pathname.startsWith('//')) return fallback;
        return parsed.pathname + parsed.search + parsed.hash;
    } catch (_) {
        return fallback;
    }
}

function triggerShake(elementOrId) {
    const el = typeof elementOrId === 'string' ? document.getElementById(elementOrId) : elementOrId;
    if (!el) return;
    el.classList.remove('dh-shake');
    void el.offsetWidth;
    el.classList.add('dh-shake');
}

function highlightJson(jsonText) {
    const escaped = String(jsonText).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
    return escaped.replace(
        /("(\\u[a-zA-Z0-9]{4}|\\[^u]|[^\\"])*"(\s*:)?|\b(true|false|null)\b|-?\d+(?:\.\d*)?(?:[eE][+\-]?\d+)?)/g,
        (match) => {
            // Match the .dh-tok-* rules defined in deadhook.css.
            let cls = 'dh-tok-num';
            if (/^"/.test(match)) cls = /:$/.test(match) ? 'dh-tok-key' : 'dh-tok-str';
            else if (/true|false/.test(match)) cls = 'dh-tok-bool';
            else if (/null/.test(match)) cls = 'dh-tok-null';
            return `<span class="${cls}">${match}</span>`;
        }
    );
}

function bindPasswordToggles(root = document) {
    const scope = root && typeof root.querySelectorAll === 'function' ? root : document;
    scope.querySelectorAll('[data-password-toggle]').forEach((btn) => {
        if (btn.dataset.bound === '1') return;
        btn.dataset.bound = '1';
        btn.addEventListener('click', () => {
            const targetId = btn.getAttribute('data-password-toggle');
            const input = targetId ? document.getElementById(targetId) : null;
            if (!input) return;
            const show = input.type === 'password';
            input.type = show ? 'text' : 'password';
            btn.setAttribute('aria-pressed', String(show));
            btn.textContent = show ? _coreT('client_public.core.hide_password', null, 'Hide') : _coreT('client_public.core.show_password', null, 'Show');
            btn.setAttribute('aria-label', show ? _coreT('client_public.core.hide_password_aria', null, 'Hide password') : _coreT('client_public.core.show_password_aria', null, 'Show password'));
        });
    });
}

async function switchLocalePreference(nextLocale) {
    try {
        const res = await fetch('/api/preferences/locale', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ locale: nextLocale }),
        });
        if (!res.ok) {
            showToast(await readApiError(res, _coreT('client_public.lang.switch_error', null, 'Could not update language preference.')), 'error');
            return;
        }
        window.location.reload();
    } catch (_) {
        showToast(_coreT('client_public.lang.switch_error', null, 'Could not update language preference.'), 'error');
    }
}

function initCardSpotlights() {
    if (
        !window.matchMedia('(hover: hover) and (pointer: fine)').matches ||
        window.matchMedia('(prefers-reduced-motion: reduce)').matches
    ) {
        return;
    }
    let activeCard = null;
    let activeRect = null;
    let rafId = 0;
    let pendingX = 0;
    let pendingY = 0;

    document.addEventListener('pointerenter', (e) => {
        const target = e.target instanceof Element ? e.target.closest('.dh-card--interactive, .dh-spotlight-card') : null;
        if (!target || target === activeCard) return;
        activeCard = target;
        activeRect = target.getBoundingClientRect();
        target.dataset.spotlight = 'active';
    }, { capture: true, passive: true });

    document.addEventListener('pointermove', (e) => {
        if (!activeCard) return;
        if (!activeRect) activeRect = activeCard.getBoundingClientRect();
        pendingX = e.clientX - activeRect.left;
        pendingY = e.clientY - activeRect.top;
        if (rafId) return;
        rafId = requestAnimationFrame(() => {
            rafId = 0;
            if (!activeCard) return;
            activeCard.style.setProperty('--dh-px', `${pendingX.toFixed(1)}px`);
            activeCard.style.setProperty('--dh-py', `${pendingY.toFixed(1)}px`);
        });
    }, { passive: true });

    window.addEventListener('scroll', () => { activeRect = null; }, { passive: true });

    document.addEventListener('pointerleave', (e) => {
        if (!activeCard || !(e.target instanceof Element)) return;
        if (e.target === activeCard || !activeCard.contains(e.relatedTarget)) {
            delete activeCard.dataset.spotlight;
            activeCard = null;
            activeRect = null;
        }
    }, { capture: true, passive: true });
}

function syncTabGlider(strip) {
    if (!strip || !(strip instanceof Element)) return;
    let glider = strip.querySelector(':scope > .dh-tab-glider');
    if (!glider) {
        glider = document.createElement('span');
        glider.className = 'dh-tab-glider';
        glider.setAttribute('aria-hidden', 'true');
        strip.appendChild(glider);
    }
    const tabs = Array.from(strip.querySelectorAll('[role="tab"], [aria-pressed]')).filter(
        (el) => el instanceof HTMLElement && el.offsetParent !== null
    );
    if (tabs.length < 2) {
        strip.dataset.gliderReady = 'false';
        return;
    }
    const baseTop = tabs[0].offsetTop;
    const singleRow = tabs.every((t) => Math.abs(t.offsetTop - baseTop) <= 4);
    if (!singleRow) {
        strip.dataset.gliderReady = 'false';
        return;
    }
    const active = tabs.find(
        (t) => t.getAttribute('aria-selected') === 'true' || t.getAttribute('aria-pressed') === 'true'
    );
    if (!active) {
        strip.dataset.gliderReady = 'false';
        return;
    }
    strip.style.setProperty('--dh-glider-x', `${active.offsetLeft}px`);
    strip.style.setProperty('--dh-glider-w', `${active.offsetWidth}`);
    strip.dataset.gliderReady = 'true';
}

function initTabGliders() {
    const strips = () => Array.from(document.querySelectorAll('.dh-tab-strip'));
    strips().forEach(syncTabGlider);

    document.addEventListener('click', (e) => {
        const strip = e.target instanceof Element ? e.target.closest('.dh-tab-strip') : null;
        if (strip) requestAnimationFrame(() => syncTabGlider(strip));
    });

    document.addEventListener('keydown', (e) => {
        if (e.key === 'ArrowLeft' || e.key === 'ArrowRight' || e.key === 'Home' || e.key === 'End') {
            const strip = e.target instanceof Element ? e.target.closest('.dh-tab-strip') : null;
            if (strip) requestAnimationFrame(() => syncTabGlider(strip));
        }
    });

    let resizeRaf = 0;
    window.addEventListener('resize', () => {
        if (resizeRaf) return;
        resizeRaf = requestAnimationFrame(() => {
            resizeRaf = 0;
            strips().forEach(syncTabGlider);
        });
    }, { passive: true });
}

document.addEventListener('DOMContentLoaded', () => {
    bindPasswordToggles();
    initCardSpotlights();
    initTabGliders();

    document.addEventListener('keydown', (e) => {
        if (e.key === 'Escape') {
            document.querySelectorAll('.dh-lang-menu[open], [data-mobile-nav-menu][open]').forEach((menu) => {
                const summary = menu.querySelector('summary');
                menu.removeAttribute('open');
                if (summary && typeof summary.focus === 'function') summary.focus();
            });
        }
    });

    document.addEventListener('click', (e) => {
        const target = e.target instanceof Element ? e.target : null;
        document.querySelectorAll('.dh-lang-menu[open], [data-mobile-nav-menu][open]').forEach((menu) => {
            if (!target || !menu.contains(target)) menu.removeAttribute('open');
        });
        const switchLink = target ? target.closest('[data-locale-switch]') : null;
        if (switchLink) {
            const nextLocale = switchLink.getAttribute('data-locale-switch');
            if (nextLocale) {
                const secureFlag = window.location.protocol === 'https:' ? '; Secure' : '';
                document.cookie = `deadhook_locale=${encodeURIComponent(nextLocale)}; Path=/; Max-Age=31536000; SameSite=Lax${secureFlag}`;
            }
            const hash = window.location.hash;
            if (hash && switchLink instanceof HTMLAnchorElement) {
                const rawHref = switchLink.getAttribute('href') || '';
                if (rawHref && !rawHref.includes('#')) switchLink.setAttribute('href', `${rawHref}${hash}`);
            }
            return;
        }
        const setLocaleBtn = target ? target.closest('[data-action="set-locale"]') : null;
        if (setLocaleBtn) {
            const nextLocale = setLocaleBtn.getAttribute('data-locale');
            if (nextLocale) switchLocalePreference(nextLocale);
        }
    });
});

window.DeadHookHud = {
    extractErrorMessage,
    readApiError,
    scramble,
    sanitizeNextPath,
    triggerShake,
    highlightJson,
    copyToClipboard,
    showToast,
    bindPasswordToggles,
    syncTabGlider,
};
