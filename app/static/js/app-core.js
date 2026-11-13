// Shared client behavior for all DeadHook pages.
// Top-level function declarations stay global for inline template handlers.

// Add X-Requested-With to fetch calls and show session banner on 401.
(function () {
    const originalFetch = window.fetch;
    window.fetch = async function (url, options = {}) {
        options = options || {};
        options.headers = options.headers || {};
        if (options.headers instanceof Headers) {
            if (!options.headers.has('X-Requested-With')) {
                options.headers.set('X-Requested-With', 'XMLHttpRequest');
            }
        } else if (Array.isArray(options.headers)) {
            options.headers.push(['X-Requested-With', 'XMLHttpRequest']);
        } else {
            options.headers['X-Requested-With'] = 'XMLHttpRequest';
        }
        const res = await originalFetch(url, options);
        const path = window.location.pathname;
        const isAuthPage = path === '/login' || path === '/register' || path.startsWith('/auth/');
        if (!isAuthPage && (res.status === 401 || (res.redirected && res.url && res.url.includes('/login')))) {
            const banner = document.getElementById('session-banner');
            if (banner) banner.hidden = false;
        }
        return res;
    };
})();

// Restore saved flash toast and bind secret toggles after DOM loads.
document.addEventListener('DOMContentLoaded', () => {
    try {
        const raw = sessionStorage.getItem('dh_flash');
        if (raw) {
            sessionStorage.removeItem('dh_flash');
            const parsed = JSON.parse(raw);
            if (parsed && parsed.message) {
                showToast(parsed.message, parsed.type || 'success');
            }
        }
    } catch (e) { /* Ignore storage errors. */ }

    if (window.DeadHookHud && typeof window.DeadHookHud.bindSecretToggles === 'function') {
        window.DeadHookHud.bindSecretToggles(document);
    }
});

// Control mobile navigation drawer state and keyboard dismissal.
(function () {
    const btn = document.getElementById('nav-toggle');
    const menu = document.getElementById('nav-menu');
    if (!btn || !menu) return;
    function isOpen() {
        return btn.getAttribute('aria-expanded') === 'true';
    }
    function setOpen(open, returnFocus = false) {
        btn.setAttribute('aria-expanded', String(open));
        menu.classList.toggle('hidden', !open);
        menu.classList.toggle('flex', open);
        if (returnFocus) btn.focus();
    }
    btn.addEventListener('click', () => {
        setOpen(!isOpen());
    });
    menu.addEventListener('click', (e) => {
        if (e.target.closest('a')) setOpen(false);
    });
    document.addEventListener('click', (e) => {
        if (isOpen() && !menu.contains(e.target) && !btn.contains(e.target)) {
            setOpen(false);
        }
    });
    document.addEventListener('keydown', (e) => {
        if (e.key === 'Escape' && isOpen()) {
            setOpen(false, true);
        }
    });
    window.matchMedia('(min-width: 1024px)').addEventListener('change', (e) => {
        if (e.matches) setOpen(false);
    });
})();

// Dismiss help tooltips on Escape and clear state on pointer or focus exit.
(function () {
    const SEL = '.dh-help-btn';
    function buttonFor(node) {
        if (!node || !node.closest) return null;
        return node.closest(SEL);
    }
    function clear(btn, next) {
        if (btn && (!next || !btn.contains(next))) btn.removeAttribute('data-dismissed');
    }
    document.addEventListener('keydown', (e) => {
        if (e.key !== 'Escape') return;
        const btn = buttonFor(document.activeElement);
        if (btn) btn.setAttribute('data-dismissed', '');
    });
    document.addEventListener('focusout', (e) => {
        clear(buttonFor(e.target), e.relatedTarget);
    });
    document.addEventListener('mouseout', (e) => {
        clear(buttonFor(e.target), e.relatedTarget);
    });
    document.addEventListener('focusin', (e) => {
        const btn = buttonFor(e.target);
        if (btn) btn.removeAttribute('data-dismissed');
    });
    document.addEventListener('pointerover', (e) => {
        const btn = buttonFor(e.target);
        if (btn) btn.removeAttribute('data-dismissed');
    });
})();

function showToast(message, type = 'success') {
    const toast = document.getElementById('toast');
    if (!toast) return;
    if (window._toastTimer) {
        clearTimeout(window._toastTimer);
    }
    const isOk = type === 'success';
    const prefix = isOk ? '[OK] ' : '[ERR] ';
    toast.textContent = prefix + String(message || '');
    toast.className = isOk
        ? 'dh-hud-toast dh-hud-toast--ok dh-crosshairs translate-y-0 opacity-100'
        : 'dh-hud-toast dh-hud-toast--err dh-crosshairs translate-y-0 opacity-100';
    const duration = isOk ? 3500 : 6000;
    window._toastTimer = setTimeout(() => {
        toast.classList.remove('translate-y-0', 'opacity-100');
        toast.classList.add('translate-y-20', 'opacity-0', 'pointer-events-none');
    }, duration);
}

function reloadWithToast(message, type = 'success') {
    try {
        sessionStorage.setItem('dh_flash', JSON.stringify({ message, type }));
    } catch (e) { /* Ignore storage errors. */ }
    window.location.reload();
}

async function copyToClipboard(text) {
    try {
        await navigator.clipboard.writeText(text);
        showToast('Copied to clipboard!');
    } catch (err) {
        showToast('Failed to copy', 'error');
    }
}

function escapeHtml(str) {
    if (str === null || str === undefined) return '';
    return String(str)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

// Export shared HUD utilities for scramble effects, modals, and secret masking.
(function () {
    const SCRAMBLE_GLYPHS = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789/+-:#[]';
    const MASKED_TEXT = '•••••••••••••••• [MASKED]';
    const SENSITIVE_EXACT = new Set([
        'auth',
        'authorization',
        'bearer',
        'cookie',
        'set_cookie',
        'proxy_authorization',
        'key',
        'sig',
        'x_csrf_token',
        'x_xsrf_token',
    ]);
    const SENSITIVE_PARTS = [
        'token',
        'secret',
        'password',
        'passwd',
        'api_key',
        'apikey',
        'credential',
        'signature',
        'hmac',
        'private_key',
        'access_key',
    ];

    const scrambleRafMap = new WeakMap();
    const boundControls = new WeakSet();

    function prefersReducedMotion() {
        return typeof window.matchMedia === 'function'
            && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    }

    function scramble(el, targetText, durationMs = 240) {
        if (!el) return;
        const nextText = targetText === null || targetText === undefined ? '' : String(targetText);
        const activeRaf = scrambleRafMap.get(el);
        if (activeRaf !== undefined) {
            window.cancelAnimationFrame(activeRaf);
            scrambleRafMap.delete(el);
        }

        if (prefersReducedMotion() || nextText.length === 0 || durationMs <= 0) {
            el.textContent = nextText;
            return;
        }

        const startMs = performance.now();
        const len = nextText.length;

        const tick = (nowMs) => {
            const progress = Math.max(0, Math.min(1, (nowMs - startMs) / durationMs));
            const revealed = Math.floor(progress * len);
            let out = '';
            for (let i = 0; i < len; i++) {
                const ch = nextText[i];
                if (ch === ' ' || i < revealed) {
                    out += ch;
                } else {
                    out += SCRAMBLE_GLYPHS[(i + Math.floor(nowMs / 35)) % SCRAMBLE_GLYPHS.length];
                }
            }
            el.textContent = out;

            if (progress < 1) {
                scrambleRafMap.set(el, window.requestAnimationFrame(tick));
            } else {
                scrambleRafMap.delete(el);
                el.textContent = nextText;
            }
        };

        scrambleRafMap.set(el, window.requestAnimationFrame(tick));
    }

    function confirmModal(options) {
        const opts = options || {};
        const title = String(opts.title || 'CONFIRM ACTION');
        const message = String(opts.message || 'Proceed with this operation?');
        const confirmLabel = String(opts.confirmLabel || 'CONFIRM');
        const cancelLabel = String(opts.cancelLabel || 'CANCEL');
        const tone = String(opts.tone || 'amber').toLowerCase();

        const toneMap = {
            amber: { color: 'var(--dh-amber)', btnClass: 'dh-btn-amber', tag: 'STASIS // GATE' },
            crimson: { color: 'var(--dh-crimson)', btnClass: 'dh-btn-crimson', tag: 'CRITICAL // GATE' },
            cyan: { color: 'var(--dh-cyan)', btnClass: 'dh-btn-primary', tag: 'CONSOLE // GATE' },
            violet: { color: 'var(--dh-violet)', btnClass: 'dh-btn-primary', tag: 'INGRESS // GATE' },
        };
        const toneSpec = toneMap[tone] || toneMap.amber;

        return new Promise((resolve) => {
            const previousFocus = document.activeElement instanceof HTMLElement
                ? document.activeElement
                : null;

            const backdrop = document.createElement('div');
            backdrop.className = 'dh-modal-backdrop';

            const panel = document.createElement('div');
            panel.className = 'dh-hud-frame dh-crosshairs dh-modal-panel';
            panel.setAttribute('role', 'dialog');
            panel.setAttribute('aria-modal', 'true');
            panel.style.setProperty('--dh-card-accent', toneSpec.color);
            panel.style.setProperty('--dh-reticle', toneSpec.color);

            const uid = 'dh-modal-' + Math.random().toString(36).slice(2, 8);
            const titleId = uid + '-title';
            const descId = uid + '-desc';
            panel.setAttribute('aria-labelledby', titleId);
            panel.setAttribute('aria-describedby', descId);

            const head = document.createElement('div');
            head.className = 'dh-hud-frame-head';

            const titleEl = document.createElement('span');
            titleEl.id = titleId;
            titleEl.className = 'dh-hud-frame-title';
            titleEl.textContent = '[' + title + ']';

            const statusEl = document.createElement('span');
            statusEl.className = 'dh-hud-frame-status';
            statusEl.textContent = toneSpec.tag;

            head.appendChild(titleEl);
            head.appendChild(statusEl);

            const body = document.createElement('div');
            body.className = 'dh-hud-frame-body';

            const msgEl = document.createElement('p');
            msgEl.id = descId;
            msgEl.className = 'dh-modal-message';
            msgEl.textContent = message;

            const actions = document.createElement('div');
            actions.className = 'dh-modal-actions';

            const cancelBtn = document.createElement('button');
            cancelBtn.type = 'button';
            cancelBtn.className = 'dh-btn-ghost';
            cancelBtn.textContent = cancelLabel;

            const confirmBtn = document.createElement('button');
            confirmBtn.type = 'button';
            confirmBtn.className = toneSpec.btnClass;
            confirmBtn.textContent = confirmLabel;

            actions.appendChild(cancelBtn);
            actions.appendChild(confirmBtn);
            body.appendChild(msgEl);
            body.appendChild(actions);
            panel.appendChild(head);
            panel.appendChild(body);
            backdrop.appendChild(panel);
            document.body.appendChild(backdrop);

            let settled = false;
            function cleanup(result) {
                if (settled) return;
                settled = true;
                document.removeEventListener('keydown', onKeyDown, true);
                backdrop.remove();
                if (previousFocus && previousFocus.isConnected) {
                    previousFocus.focus();
                }
                resolve(result);
            }

            function getFocusable() {
                return Array.from(panel.querySelectorAll(
                    'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
                ));
            }

            function onKeyDown(e) {
                if (e.key === 'Escape') {
                    e.preventDefault();
                    e.stopPropagation();
                    cleanup(false);
                    return;
                }
                if (e.key === 'Tab') {
                    const focusables = getFocusable();
                    if (focusables.length === 0) return;
                    const first = focusables[0];
                    const last = focusables[focusables.length - 1];
                    if (e.shiftKey && document.activeElement === first) {
                        e.preventDefault();
                        last.focus();
                    } else if (!e.shiftKey && document.activeElement === last) {
                        e.preventDefault();
                        first.focus();
                    }
                }
            }

            document.addEventListener('keydown', onKeyDown, true);
            backdrop.addEventListener('click', (e) => {
                if (e.target === backdrop) cleanup(false);
            });
            cancelBtn.addEventListener('click', () => cleanup(false));
            confirmBtn.addEventListener('click', () => cleanup(true));

            cancelBtn.focus();
        });
    }

    function navigate(url) {
        if (!url) return Promise.resolve();
        const target = String(url);
        if (prefersReducedMotion()) {
            window.location.href = target;
            return Promise.resolve();
        }
        return new Promise((resolve) => {
            window.setTimeout(() => {
                window.location.href = target;
                resolve();
            }, 220);
        });
    }

    function navigateWithTransition(url) {
        return navigate(url);
    }

    function isSensitiveKey(keyName) {
        const normalized = String(keyName || '').trim().toLowerCase().replace(/-/g, '_');
        if (!normalized) return false;
        if (SENSITIVE_EXACT.has(normalized)) return true;
        return SENSITIVE_PARTS.some((part) => normalized.includes(part));
    }

    function maskSecret() {
        return MASKED_TEXT;
    }

    function bindSecretToggles(root = document) {
        const scope = root && typeof root.querySelectorAll === 'function' ? root : document;

        scope.querySelectorAll('[data-secret-toggle]').forEach((btn) => {
            if (boundControls.has(btn)) return;
            boundControls.add(btn);
            btn.addEventListener('click', () => {
                const container = btn.closest('.dh-kv-val-wrap, .dh-kv-row, tr, div') || btn.parentElement;
                const valEl = container ? container.querySelector('[data-secret-val]') : null;
                if (!valEl) return;
                const rawVal = valEl.getAttribute('data-secret-val') || '';
                const isMasked = valEl.getAttribute('data-secret-state') !== 'revealed';
                if (isMasked) {
                    valEl.setAttribute('data-secret-state', 'revealed');
                    btn.setAttribute('aria-pressed', 'true');
                    btn.textContent = '[MASK]';
                    scramble(valEl, rawVal, 200);
                } else {
                    valEl.setAttribute('data-secret-state', 'masked');
                    btn.setAttribute('aria-pressed', 'false');
                    btn.textContent = '[REVEAL]';
                    const activeRaf = scrambleRafMap.get(valEl);
                    if (activeRaf !== undefined) {
                        window.cancelAnimationFrame(activeRaf);
                        scrambleRafMap.delete(valEl);
                    }
                    valEl.textContent = maskSecret(rawVal);
                }
            });
        });

        scope.querySelectorAll('[data-secret-copy]').forEach((btn) => {
            if (boundControls.has(btn)) return;
            boundControls.add(btn);
            btn.addEventListener('click', () => {
                const container = btn.closest('.dh-kv-val-wrap, .dh-kv-row, tr, div') || btn.parentElement;
                const secretEl = container ? container.querySelector('[data-secret-val]') : null;
                const copyEl = container ? container.querySelector('[data-copy-value]') : null;
                const raw = secretEl
                    ? (secretEl.getAttribute('data-secret-val') || '')
                    : (copyEl ? (copyEl.getAttribute('data-copy-value') || copyEl.textContent || '') : '');
                copyToClipboard(raw);
            });
        });
    }

    function setReticle(colorCss, target = 'auth-frame') {
        const el = typeof target === 'string'
            ? (document.getElementById(target) || document.querySelector(target))
            : target;
        if (!el) return;
        el.style.setProperty('--dh-reticle', colorCss);
        el.style.setProperty('--dh-card-accent', colorCss);
    }

    function triggerShake(target = 'auth-frame') {
        const el = typeof target === 'string'
            ? (document.getElementById(target) || document.querySelector(target))
            : target;
        if (!el) return;
        el.classList.remove('dh-shake');
        void el.offsetWidth;
        el.classList.add('dh-shake');
        window.setTimeout(() => el.classList.remove('dh-shake'), 220);
    }

    window.DeadHookHud = {
        scramble,
        confirmModal,
        navigate,
        navigateWithTransition,
        isSensitiveKey,
        maskSecret,
        bindSecretToggles,
        setReticle,
        triggerShake,
    };
})();
