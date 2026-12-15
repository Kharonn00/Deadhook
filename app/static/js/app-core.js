// Shared client behavior for all DeadHook pages.
// Top-level function declarations stay global for inline template handlers.
// base.html loads this file through a script tag with a versioned query string.
// The static_url helper appends a content hash, so browsers fetch a fresh copy after a change.
// The script tag needs no nonce. Only inline scripts use a nonce under this CSP.
// The window.DeadHookHud object exposes the shared helpers to every page.

// Add X-Requested-With to same-origin fetch calls and show session banner on 401.
// The header lets the backend tell an API call apart from a page navigation.
// Auth pages skip the banner check. A 401 there is an expected login failure.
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

        const res = await originalFetch(url, nextOptions);
        const rawPath = window.location.pathname || '/';
        const path = rawPath.replace(/^\/(es|fr|nl)(?=\/|$)/, '') || '/';
        const isAuthPage = path === '/login'
            || path === '/register'
            || path === '/signup'
            || path.startsWith('/auth/')
            || path.startsWith('/forgot-password')
            || path.startsWith('/reset-password')
            || path.startsWith('/verify-email');
        if (!isAuthPage && (res.status === 401 || (res.redirected && res.url && res.url.includes('/login')))) {
            if (window.DeadHookHud && typeof window.DeadHookHud.showSessionBanner === 'function') {
                window.DeadHookHud.showSessionBanner();
            } else {
                const banner = document.getElementById('session-banner');
                if (banner) banner.hidden = false;
            }
        }
        return res;
    };
})();

// Localize a key via DeadHookI18n when loaded, or fall back to the English string.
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

// The API returns plain strings, validation arrays, or nested detail objects.
// The function maps each shape to one readable line for toasts and banners.
function extractErrorMessage(data, fallback = _coreT('client_public.core.request_failed', null, 'Request failed.')) {
    if (data === null || data === undefined) return fallback;
    if (typeof data === 'string') return data.trim() || fallback;
    if (typeof data === 'object') {
        if (Array.isArray(data)) {
            return extractErrorMessage({ detail: data }, fallback);
        }
        const detail = (data.detail !== undefined && data.detail !== null)
            ? data.detail
            : ((data.error !== undefined && data.error !== null)
                ? data.error
                : data.message);
        if (typeof detail === 'string') {
            return detail.trim() || fallback;
        }
        if (Array.isArray(detail)) {
            // Pydantic prefixes each location with a wrapper such as body or query.
            // The wrapper adds no meaning for users, so the code drops it.
            const wrappers = new Set(['body', 'query', 'path', 'header', 'cookie']);
            const parts = [];
            const seen = new Set();
            for (const item of detail) {
                let entry = '';
                if (typeof item === 'string') {
                    entry = item.trim();
                } else if (item && typeof item === 'object') {
                    const rawMsg = typeof item.msg === 'string'
                        ? item.msg.trim()
                        : (typeof item.message === 'string' ? item.message.trim() : '');
                    if (!rawMsg) continue;
                    let cleanMsg = rawMsg.replace(/^Value error,\s*/i, '');
                    if (window.DeadHookI18n && item.type === 'string_too_short' && item.ctx && item.ctx.min_length !== undefined) {
                        cleanMsg = _coreT('client_public.validation.string_too_short', { min: item.ctx.min_length }, cleanMsg);
                    } else if (window.DeadHookI18n && item.type === 'string_pattern_mismatch') {
                        cleanMsg = _coreT('client_public.validation.string_pattern_mismatch', null, cleanMsg);
                    }
                    const rawLoc = Array.isArray(item.loc) ? item.loc.map((seg) => String(seg)) : [];
                    const locParts = (rawLoc.length > 0 && wrappers.has(rawLoc[0]))
                        ? rawLoc.slice(1)
                        : rawLoc;
                    const rawField = locParts.join('.');
                    const field = _localizeFieldName(rawField);
                    entry = field ? `${field}: ${cleanMsg}` : cleanMsg;
                }
                // Repeated validation messages collapse into one entry.
                if (entry && !seen.has(entry)) {
                    seen.add(entry);
                    parts.push(entry);
                }
            }
            return parts.length > 0 ? parts.join('; ') : fallback;
        }
        if (detail && typeof detail === 'object') {
            if (typeof detail.msg === 'string' && detail.msg.trim()) return detail.msg.trim();
            if (typeof detail.message === 'string' && detail.message.trim()) return detail.message.trim();
            return fallback;
        }
    }
    return fallback;
}

// An error body may be JSON, plain text, or an HTML error page.
// HTML output starts with a tag and holds no useful message, so it maps to the fallback.
async function readApiError(res, fallback = _coreT('client_public.core.request_failed', null, 'Request failed.')) {
    let rawText = '';
    try {
        rawText = await res.text();
    } catch (_) {
        return fallback;
    }
    const trimmed = String(rawText || '').trim();
    if (!trimmed) return fallback;
    try {
        const parsed = JSON.parse(trimmed);
        if (parsed && parsed.error_code === 'errors.api.verify_email_required') {
            showVerifyGate(parsed.detail);
        }
        return extractErrorMessage(parsed, fallback);
    } catch (_) {
        if (trimmed.startsWith('<')) return fallback;
        return trimmed.length > 240 ? `${trimmed.slice(0, 240)}...` : trimmed;
    }
}

// The email-verification 403 is a dead end when it only fires a transient
// toast. base.html already renders a persistent #verify-email-banner with a
// resend action when the mail backend is configured; only inject this gate
// when that banner is absent (banner-less contexts would strand the user).
function showVerifyGate(message) {
    if (document.getElementById('dh-verify-gate')) return;
    if (document.getElementById('verify-email-banner')) return;
    const host = document.getElementById('main') || document.body;
    const banner = document.createElement('div');
    banner.id = 'dh-verify-gate';
    banner.setAttribute('role', 'alert');
    banner.className = 'dh-verify-gate';
    const text = document.createElement('span');
    text.className = 'dh-verify-gate-msg';
    text.textContent = message || '';
    const resend = document.createElement('button');
    resend.type = 'button';
    resend.id = 'dh-verify-gate-resend';
    resend.className = 'dh-btn-ghost dh-touch';
    resend.textContent = _coreT('client_public.core.verify_gate_resend', null, 'Resend verification email');
    resend.addEventListener('click', async () => {
        resend.disabled = true;
        try {
            const res = await fetch('/auth/verify-email/resend', {
                method: 'POST',
                headers: { 'X-Requested-With': 'XMLHttpRequest' },
            });
            if (res.ok) {
                const data = await res.json().catch(() => ({}));
                showToast(data.message || _coreT('client_public.core.verify_gate_sending', null, 'Verification email sent.'), 'success');
            } else {
                showToast(await readApiError(res, _coreT('client_public.core.verify_gate_resend_failed', null, 'Could not resend the verification email.')), 'error');
            }
        } catch (_) {
            showToast(_coreT('client_public.core.verify_gate_resend_failed', null, 'Could not resend the verification email.'), 'error');
        } finally {
            resend.disabled = false;
        }
    });
    banner.appendChild(text);
    banner.appendChild(resend);
    host.prepend(banner);
}

function showToast(message, type = 'success') {
    const toast = document.getElementById('toast');
    if (!toast) return;
    // A new toast cancels the hide timer of the previous toast.
    if (window._toastTimer) {
        clearTimeout(window._toastTimer);
    }
    const isOk = type === 'success';
    const okFallback = _coreT('client_public.core.done', null, 'Done');
    const errFallback = _coreT('client_public.core.request_failed', null, 'Request failed.');
    const text = (message && typeof message === 'object')
        ? extractErrorMessage(message, isOk ? okFallback : errFallback)
        : String(message || '');
    const prefix = isOk
        ? _coreT('client_public.core.toast_ok_prefix', null, '[OK] ')
        : _coreT('client_public.core.toast_err_prefix', null, '[ERR] ');
    toast.textContent = prefix + text;
    toast.style.borderColor = isOk ? 'rgba(16, 185, 129, 0.5)' : 'rgba(244, 63, 94, 0.55)';
    toast.style.color = isOk ? '#6EE7B7' : '#FDA4AF';
    toast.classList.remove('translate-y-20', 'opacity-0', 'pointer-events-none');
    toast.classList.add('translate-y-0', 'opacity-100');
    // Errors stay on screen longer than successes.
    const duration = isOk ? 3500 : 6000;
    window._toastTimer = setTimeout(() => {
        toast.classList.remove('translate-y-0', 'opacity-100');
        toast.classList.add('translate-y-20', 'opacity-0', 'pointer-events-none');
    }, duration);
}

// sessionStorage keeps the message alive across the reload.
// The DOMContentLoaded handler in this file shows the message after the new page loads.
function reloadWithToast(message, type = 'success') {
    try {
        sessionStorage.setItem('dh_flash', JSON.stringify({ message, type }));
    } catch (e) { /* Ignore storage errors. */ }
    window.location.reload();
}

async function copyToClipboard(text, triggerBtn) {
    try {
        await navigator.clipboard.writeText(text);
        showToast(_coreT('client_public.core.copied', null, 'Copied to clipboard'));
        if (triggerBtn && triggerBtn.isConnected) {
            if (!triggerBtn.dataset.copyOrigText) {
                triggerBtn.dataset.copyOrigText = triggerBtn.textContent || '';
            }
            if (triggerBtn._copyTimer) {
                window.clearTimeout(triggerBtn._copyTimer);
            }
            const rect = triggerBtn.getBoundingClientRect();
            if (rect.width > 0) {
                triggerBtn.style.minInlineSize = `${Math.ceil(rect.width)}px`;
            }
            triggerBtn.textContent = _coreT('client_public.core.btn_copied', null, '[COPIED]');
            triggerBtn.classList.remove('dh-copy-success');
            // Force a reflow so repeated clicks replay the pop keyframe cleanly.
            void triggerBtn.offsetWidth;
            triggerBtn.classList.add('dh-copy-success');
            triggerBtn._copyTimer = window.setTimeout(() => {
                triggerBtn.textContent = triggerBtn.dataset.copyOrigText || _coreT('client_app.drawer.btn_copy', null, '[COPY]');
                triggerBtn.style.minInlineSize = '';
                triggerBtn.classList.remove('dh-copy-success');
                delete triggerBtn.dataset.copyOrigText;
                triggerBtn._copyTimer = null;
            }, 1200);
        }
    } catch (err) {
        showToast(_coreT('client_public.core.copy_failed', null, 'Failed to copy'), 'error');
    }
}

// Template literals build HTML markup. Every dynamic value passes through this escape first.
function escapeHtml(str) {
    if (str === null || str === undefined) return '';
    return String(str)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

// Export shared HUD utilities, native <dialog> modals, Cmd+K palette, and slide-over inspector.
(function () {
    const SCRAMBLE_GLYPHS = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789/+-:#[]';
    function getMaskedText() {
        return _coreT('client_public.core.masked_text', null, '•••••••••••••••• [MASKED]');
    }
    const SENSITIVE_EXACT = new Set([
        'auth', 'authorization', 'bearer', 'cookie', 'set_cookie',
        'proxy_authorization', 'key', 'sig', 'x_csrf_token', 'x_xsrf_token',
    ]);
    const SENSITIVE_PARTS = [
        'auth', 'bearer', 'cookie', 'token', 'secret', 'password', 'passwd',
        'api_key', 'apikey', 'credential', 'signature', 'hmac', 'private_key', 'access_key',
    ];

    const scrambleRafMap = new WeakMap();
    const boundControls = new WeakSet();
    let confirmDialogSeq = 0;

    function prefersReducedMotion() {
        return typeof window.matchMedia === 'function'
            && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    }

    // Fallback for browsers without <dialog closedby="any">
    function enableLightDismissFallback(dialog) {
        if (!dialog || ('closedBy' in HTMLDialogElement.prototype)) return;
        let pressedOutside = false;
        const outside = (e) => {
            const r = dialog.getBoundingClientRect();
            return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
        };
        dialog.addEventListener('pointerdown', (e) => { pressedOutside = outside(e); });
        dialog.addEventListener('pointerup', (e) => {
            if (pressedOutside && outside(e)) dialog.close('');
        });
    }

    // The animation reveals the final text from the left, and random glyphs cover the rest.
    // A WeakMap tracks the active frame for each element, so a new call cancels the old loop.
    // Users with reduced motion skip the animation and get the final text at once.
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
                out += (ch === ' ' || i < revealed)
                    ? ch
                    : SCRAMBLE_GLYPHS[(i + Math.floor(nowMs / 35)) % SCRAMBLE_GLYPHS.length];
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
        const title = String(opts.title || _coreT('client_public.confirm.default_title', null, 'CONFIRM ACTION'));
        const message = String(opts.message || _coreT('client_public.confirm.default_message', null, 'Proceed with this operation?'));
        const confirmLabel = String(opts.confirmLabel || _coreT('client_public.confirm.default_confirm', null, 'CONFIRM'));
        const cancelLabel = String(opts.cancelLabel || _coreT('client_public.confirm.default_cancel', null, 'CANCEL'));
        const tone = String(opts.tone || 'amber').toLowerCase();

        const toneMap = {
            amber: { btnClass: 'dh-btn-amber', tag: _coreT('client_public.confirm.tag_amber', null, 'STASIS // GATE') },
            crimson: { btnClass: 'dh-btn-danger', tag: _coreT('client_public.confirm.tag_crimson', null, 'CRITICAL // GATE') },
            cyan: { btnClass: 'dh-btn-primary', tag: _coreT('client_public.confirm.tag_cyan', null, 'CONSOLE // GATE') },
            violet: { btnClass: 'dh-btn-primary', tag: _coreT('client_public.confirm.tag_violet', null, 'INGRESS // GATE') },
        };
        const toneSpec = toneMap[tone] || toneMap.amber;

        // The function builds a fresh dialog for each call and removes it after the close event.
        return new Promise((resolve) => {
            const uid = 'dh-confirm-' + (++confirmDialogSeq);
            const dialog = document.createElement('dialog');
            dialog.setAttribute('closedby', 'any');
            dialog.setAttribute('aria-labelledby', uid + '-title');
            dialog.setAttribute('aria-describedby', uid + '-desc');

            dialog.innerHTML = `
                <div class="dh-modal-panel">
                    <div class="dh-hud-frame-head">
                        <h2 id="${uid}-title" class="dh-hud-frame-title">[${escapeHtml(title)}]</h2>
                        <span class="dh-hud-frame-status">${escapeHtml(toneSpec.tag)}</span>
                    </div>
                    <form method="dialog" class="p-5 space-y-5">
                        <p id="${uid}-desc" class="text-sm text-slate-300 leading-relaxed">${escapeHtml(message)}</p>
                        <div class="flex flex-wrap items-center justify-end gap-2.5">
                            <button type="submit" value="cancel" autofocus class="dh-btn-ghost dh-touch">${escapeHtml(cancelLabel)}</button>
                            <button type="submit" value="confirm" class="${toneSpec.btnClass} dh-touch">${escapeHtml(confirmLabel)}</button>
                        </div>
                    </form>
                </div>
            `;

            document.body.appendChild(dialog);
            enableLightDismissFallback(dialog);

            dialog.addEventListener('close', () => {
                const confirmed = dialog.returnValue === 'confirm';
                dialog.returnValue = '';
                dialog.remove();
                resolve(confirmed);
            }, { once: true });

            dialog.showModal();
        });
    }

    // The function accepts only a safe same-origin path for a redirect.
    // Control characters and backslashes can bypass filters, so the check also runs on the decoded value.
    // A path must start with one slash. A value like //host would leave this origin.
    function sanitizeNextPath(raw, fallback = '/dashboard') {
        if (typeof raw !== 'string' || !raw) return fallback;
        if (/[\x00-\x1f\x7f\\]/.test(raw)) return fallback;
        try {
            if (/[\x00-\x1f\x7f\\]/.test(decodeURIComponent(raw))) return fallback;
        } catch (_) {
            return fallback;
        }
        if (!raw.startsWith('/') || raw.startsWith('//')) return fallback;
        try {
            const parsed = new URL(raw, window.location.origin);
            if (parsed.origin !== window.location.origin) return fallback;
            if (!parsed.pathname.startsWith('/') || parsed.pathname.startsWith('//')) return fallback;
            return parsed.pathname + parsed.search + parsed.hash;
        } catch (_) {
            return fallback;
        }
    }

    // The banner rewrites the login link, so the user returns to the current page after login.
    function showSessionBanner() {
        const banner = document.getElementById('session-banner');
        if (!banner) return;
        const loginLink = banner.querySelector('a[href^="/login"]');
        if (loginLink) {
            const nextTarget = window.location.pathname + window.location.search;
            loginLink.setAttribute('href', `/login?next=${encodeURIComponent(nextTarget)}`);
        }
        banner.hidden = false;
    }

    function isSensitiveKey(keyName) {
        const normalized = String(keyName || '').trim().toLowerCase().replace(/-/g, '_');
        if (!normalized) return false;
        if (SENSITIVE_EXACT.has(normalized)) return true;
        return SENSITIVE_PARTS.some((part) => normalized.includes(part));
    }

    function maskSecret() {
        return getMaskedText();
    }

    // Rebuilt HTML creates new buttons. The WeakSet stops a second listener on the same button.
    function bindSecretToggles(root = document) {
        const scope = root && typeof root.querySelectorAll === 'function' ? root : document;

        scope.querySelectorAll('[data-secret-toggle]').forEach((btn) => {
            if (boundControls.has(btn)) return;
            boundControls.add(btn);
            btn.addEventListener('click', () => {
                const container = btn.closest('.dh-kv-val-wrap, .dh-kv-row, tr') || btn.parentElement;
                const valEl = container ? container.querySelector('[data-secret-val]') : null;
                if (!valEl) return;
                const rawVal = valEl.getAttribute('data-secret-val') || '';
                const isMasked = valEl.getAttribute('data-secret-state') !== 'revealed';
                if (isMasked) {
                    valEl.setAttribute('data-secret-state', 'revealed');
                    btn.setAttribute('aria-pressed', 'true');
                    btn.textContent = _coreT('client_public.core.btn_mask', null, '[MASK]');
                    scramble(valEl, rawVal, 160);
                } else {
                    valEl.setAttribute('data-secret-state', 'masked');
                    btn.setAttribute('aria-pressed', 'false');
                    btn.textContent = _coreT('client_public.core.btn_reveal', null, '[REVEAL]');
                    // A running scramble would overwrite the mask. The code cancels its frame first.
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
                const container = btn.closest('.dh-kv-val-wrap, .dh-kv-row, tr') || btn.parentElement;
                const secretEl = container ? container.querySelector('[data-secret-val]') : null;
                const copyEl = container ? container.querySelector('[data-copy-value]') : null;
                const raw = secretEl
                    ? (secretEl.getAttribute('data-secret-val') || '')
                    : (copyEl ? (copyEl.getAttribute('data-copy-value') || copyEl.textContent || '') : '');
                copyToClipboard(raw, btn);
            });
        });
    }

    function bindPasswordToggles(root = document) {
        const scope = root && typeof root.querySelectorAll === 'function' ? root : document;
        scope.querySelectorAll('[data-password-toggle]').forEach((btn) => {
            if (boundControls.has(btn)) return;
            boundControls.add(btn);
            btn.addEventListener('click', () => {
                const targetId = btn.getAttribute('data-password-toggle');
                const input = targetId ? document.getElementById(targetId) : null;
                if (!input) return;
                const revealing = input.type === 'password';
                input.type = revealing ? 'text' : 'password';
                btn.setAttribute('aria-pressed', String(revealing));
                btn.setAttribute(
                    'aria-label',
                    revealing
                        ? _coreT('client_public.core.hide_password_aria', null, 'Hide password')
                        : _coreT('client_public.core.show_password_aria', null, 'Show password')
                );
                btn.textContent = revealing
                    ? _coreT('client_public.core.hide_password', null, 'Hide')
                    : _coreT('client_public.core.show_password', null, 'Show');
            });
        });
    }

    function triggerShake(target = 'auth-frame') {
        const el = typeof target === 'string'
            ? (document.getElementById(target) || document.querySelector(target))
            : target;
        if (!el) return;
        el.classList.remove('dh-shake');
        // The forced reflow restarts the CSS animation on repeat calls.
        void el.offsetWidth;
        el.classList.add('dh-shake');
        window.setTimeout(() => el.classList.remove('dh-shake'), 220);
    }

    // Syntax highlight JSON safely by tokenizing raw text before HTML-escaping.
    // The tokenizer escapes each text slice, so a span never wraps unescaped input.
    function highlightJson(rawText, pretty = true) {
        let formatted = rawText === null || rawText === undefined ? '' : String(rawText);
        if (pretty) {
            try {
                formatted = JSON.stringify(JSON.parse(formatted), null, 2);
            } catch (_) { /* keep raw */ }
        }
        const tokenRe = /("(?:\\u[a-zA-Z0-9]{4}|\\[^u]|[^\\"])*"(\s*:)?|\b(?:true|false|null)\b|-?\d+(?:\.\d*)?(?:[eE][+\-]?\d+)?)/g;
        let out = '';
        let lastIdx = 0;
        let match;
        while ((match = tokenRe.exec(formatted)) !== null) {
            if (match.index > lastIdx) {
                out += escapeHtml(formatted.slice(lastIdx, match.index));
            }
            const tok = match[0];
            if (tok.startsWith('"')) {
                if (match[2]) {
                    const colonIdx = tok.lastIndexOf('"') + 1;
                    out += `<span class="dh-tok-key">${escapeHtml(tok.slice(0, colonIdx))}</span>${escapeHtml(tok.slice(colonIdx))}`;
                } else {
                    out += `<span class="dh-tok-str">${escapeHtml(tok)}</span>`;
                }
            } else if (tok === 'true' || tok === 'false') {
                out += `<span class="dh-tok-bool">${escapeHtml(tok)}</span>`;
            } else if (tok === 'null') {
                out += `<span class="dh-tok-null">${escapeHtml(tok)}</span>`;
            } else {
                out += `<span class="dh-tok-num">${escapeHtml(tok)}</span>`;
            }
            lastIdx = tokenRe.lastIndex;
        }
        if (lastIdx < formatted.length) {
            out += escapeHtml(formatted.slice(lastIdx));
        }
        return out;
    }

    function getLocaleHomeUrl() {
        if (typeof window !== 'undefined' && window.DeadHookI18n && typeof window.DeadHookI18n.getLocaleHomeUrl === 'function') {
            return window.DeadHookI18n.getLocaleHomeUrl();
        }
        return '/';
    }

    async function switchLocalePreference(nextLocale) {
        try {
            const res = await fetch('/api/preferences/locale', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ locale: nextLocale }),
            });
            if (res.ok) {
                window.location.reload();
            } else {
                showToast(await readApiError(res, _coreT('client_public.lang.switch_error', null, 'Could not update language preference.')), 'error');
            }
        } catch (_) {
            showToast(_coreT('client_public.lang.switch_error', null, 'Could not update language preference.'), 'error');
        }
    }

    // Slide-over / Bottom-sheet Event Inspector Drawer
    function ensureEventDrawer() {
        let dialog = document.getElementById('dh-event-drawer');
        if (dialog) return dialog;
        dialog = document.createElement('dialog');
        dialog.id = 'dh-event-drawer';
        dialog.className = 'dh-drawer';
        dialog.setAttribute('closedby', 'any');
        dialog.setAttribute('aria-labelledby', 'dh-drawer-title');
        dialog.innerHTML = `
            <div class="dh-hud-frame-head dh-hud-frame-head--nowrap shrink-0">
                <div class="min-w-0 flex-1 flex items-center gap-2">
                    <span class="dh-live-dot" data-state="live" aria-hidden="true"></span>
                    <h2 id="dh-drawer-title" class="dh-hud-frame-title truncate">${escapeHtml(_coreT('client_app.drawer.title_default', null, 'EVENT INSPECTOR'))}</h2>
                </div>
                <div class="flex items-center gap-1.5 shrink-0">
                    <a id="dh-drawer-full-link" href="#" class="dh-btn-ghost dh-btn-micro dh-touch">${escapeHtml(_coreT('client_app.drawer.full_view_link', null, 'Full View ↗'))}</a>
                    <button type="button" id="dh-drawer-close" class="dh-btn-ghost dh-btn-micro dh-touch" aria-label="${escapeHtml(_coreT('client_app.drawer.close_aria', null, 'Close inspector'))}">${escapeHtml(_coreT('client_app.drawer.close_btn', null, 'Close'))}</button>
                </div>
            </div>
            <div id="dh-drawer-body" class="flex-1 overflow-y-auto p-4 sm:p-5 space-y-5 text-sm"></div>
            <div id="dh-drawer-footer" class="shrink-0 border-t border-white/10 bg-[#0D1017] px-4 py-3 flex flex-wrap items-center justify-between gap-2">
                <span id="dh-drawer-meta" class="font-mono text-xs text-slate-400"></span>
                <button type="button" id="dh-drawer-replay" class="dh-btn-primary dh-touch">${escapeHtml(_coreT('client_app.drawer.replay_btn', null, 'Replay Event'))}</button>
            </div>
        `;
        document.body.appendChild(dialog);
        enableLightDismissFallback(dialog);
        dialog.querySelector('#dh-drawer-close').addEventListener('click', () => dialog.close());
        return dialog;
    }

    // Module-scoped request counter: only the newest drawer open may paint.
    // Aborted fetches surface as AbortError in the older open's catch.
    let drawerRequestSeq = 0;
    let drawerAbort = null;

    async function openEventDrawer(eventId) {
        if (!eventId) return;
        const dialog = ensureEventDrawer();
        const titleEl = dialog.querySelector('#dh-drawer-title');
        const fullLink = dialog.querySelector('#dh-drawer-full-link');
        const body = dialog.querySelector('#dh-drawer-body');
        const meta = dialog.querySelector('#dh-drawer-meta');
        const replayBtn = dialog.querySelector('#dh-drawer-replay');

        titleEl.textContent = eventId;
        fullLink.href = `/events/${encodeURIComponent(eventId)}`;
        body.innerHTML = `<div class="font-mono text-xs text-slate-400 py-8 text-center">${escapeHtml(_coreT('client_app.drawer.loading', null, 'Loading event telemetry...'))}</div>`;
        meta.textContent = _coreT('client_app.drawer.fetching', null, 'Fetching...');
        replayBtn.disabled = true;
        replayBtn.textContent = _coreT('client_app.drawer.replay_btn', null, 'Replay Event');
        // The drawer dialog is reused across opens. The reset clears the handler of the previous event.
        replayBtn.onclick = null;

        if (!dialog.open) dialog.showModal();

        // Preview mode: request a capped payload and no attempt bodies (the
        // drawer never renders bodies). The full event page holds the rest.
        const reqSeq = ++drawerRequestSeq;
        if (drawerAbort) drawerAbort.abort();
        const controller = new AbortController();
        drawerAbort = controller;
        try {
            const res = await fetch(
                `/api/events/${encodeURIComponent(eventId)}?preview_bytes=16384&include_attempt_bodies=false`,
                { signal: controller.signal },
            );
            if (!res.ok) throw new Error(_coreT('client_app.drawer.load_failed', null, 'Event could not be loaded'));
            const evt = await res.json();
            if (reqSeq !== drawerRequestSeq) return; // A newer open superseded this one.

            const status = String(evt.status || 'pending').toLowerCase();
            const statusVariant = status === 'delivered' ? 'emerald'
                : status === 'retrying' ? 'amber'
                : status === 'dead_letter' ? 'crimson'
                : status === 'pending' ? 'violet' : 'muted';

            const headersObj = evt.headers || {};
            const maskedDisplay = getMaskedText();
            const btnRevealLabel = _coreT('client_app.drawer.btn_reveal', null, '[REVEAL]');
            const btnCopyLabel = _coreT('client_app.drawer.btn_copy', null, '[COPY]');
            const headerRows = Object.entries(headersObj).map(([k, v]) => {
                const sensitive = isSensitiveKey(k);
                return `
                    <tr class="dh-kv-row">
                        <th scope="row" class="dh-kv-key">${escapeHtml(k)}</th>
                        <td class="dh-kv-val-cell">
                            <div class="dh-kv-val-wrap">
                                ${sensitive
                                    ? `<code class="dh-secret-value" data-secret-val="${escapeHtml(v)}" data-secret-state="masked">${escapeHtml(maskedDisplay)}</code>`
                                    : `<code class="dh-kv-value" data-copy-value="${escapeHtml(v)}">${escapeHtml(v)}</code>`
                                }
                                <div class="dh-kv-actions">
                                    ${sensitive ? `<button type="button" class="dh-btn-ghost dh-btn-micro dh-touch" data-secret-toggle aria-pressed="false" aria-label="${escapeHtml(_coreT('client_app.drawer.reveal_aria', { key: k }, `Reveal ${k}`))}">${escapeHtml(btnRevealLabel)}</button>` : ''}
                                    <button type="button" class="dh-btn-ghost dh-btn-micro dh-touch" data-secret-copy aria-label="${escapeHtml(_coreT('client_app.drawer.copy_aria', { key: k }, `Copy ${k}`))}">${escapeHtml(btnCopyLabel)}</button>
                                </div>
                            </div>
                        </td>
                    </tr>
                `;
            }).join('') || `<tr><td colspan="2" class="text-xs text-slate-400 py-2">${escapeHtml(_coreT('client_app.drawer.no_headers', null, 'No headers recorded'))}</td></tr>`;

            const attempts = Array.isArray(evt.attempts) ? evt.attempts : [];
            const errBadgeLabel = _coreT('client_app.drawer.err_badge', null, 'ERR');
            const attemptRows = attempts.map((a) => {
                const latencyText = a.latency_ms != null
                    ? (window.DeadHookI18n ? window.DeadHookI18n.formatMs(a.latency_ms) : `${Math.round(a.latency_ms)} ms`)
                    : '—';
                const statusBadge = a.response_status_code != null
                    ? (window.DeadHookI18n ? window.DeadHookI18n.formatNumber(a.response_status_code) : String(a.response_status_code))
                    : errBadgeLabel;
                return `
                <div class="flex items-center justify-between gap-3 py-2 border-b border-white/5 last:border-0 font-mono text-xs">
                    <div class="flex items-center gap-2">
                        <span class="dh-badge ${a.is_success ? 'dh-badge--emerald' : 'dh-badge--crimson'}">${escapeHtml(statusBadge)}</span>
                        <span class="text-slate-300">${escapeHtml(_coreT('client_app.drawer.attempt_label', { number: a.attempt_number }, `Attempt #${a.attempt_number}`))}</span>
                    </div>
                    <span class="text-slate-400 tabular-nums">${escapeHtml(latencyText)}</span>
                </div>
            `;
            }).join('') || `<p class="text-xs text-slate-400 font-mono">${escapeHtml(_coreT('client_app.drawer.no_attempts', null, 'No delivery attempts recorded yet.'))}</p>`;

            const rawPayload = evt.payload_preview || evt.raw_payload || '';
            const payloadTruncated = evt.payload_truncated === true;
            const attemptsDisplay = window.DeadHookI18n
                ? window.DeadHookI18n.formatNumber(evt.attempts_count ?? 0)
                : String(evt.attempts_count ?? 0);
            const statusLabel = _coreT(`client_app.drawer.status_${status}`, null, status.toUpperCase());
            const rawProv = String(evt.provider || 'generic').toLowerCase();
            const provLabel = rawProv === 'generic'
                ? _coreT('client_app.drawer.provider_generic', null, 'GENERIC')
                : rawProv.toUpperCase();
            body.innerHTML = `
                <div class="flex flex-wrap items-center gap-2">
                    <span class="dh-badge dh-badge--${statusVariant}">${escapeHtml(statusLabel)}</span>
                    <span class="dh-badge dh-badge--cyan">${escapeHtml(provLabel)}</span>
                    ${evt.event_type ? `<span class="dh-badge dh-badge--violet">${escapeHtml(evt.event_type)}</span>` : ''}
                </div>
                <div class="dh-card p-3.5 space-y-1.5 font-mono text-xs">
                    <div class="flex justify-between gap-2"><span class="text-slate-400">${escapeHtml(_coreT('client_app.drawer.label_method', null, 'METHOD'))}</span><span class="text-white">${escapeHtml(evt.http_method || 'POST')}</span></div>
                    <div class="flex justify-between gap-2"><span class="text-slate-400">${escapeHtml(_coreT('client_app.drawer.label_attempts', null, 'ATTEMPTS'))}</span><span class="text-white tabular-nums">${escapeHtml(attemptsDisplay)}</span></div>
                    ${evt.last_error ? `<div class="pt-1 text-rose-300 break-words">${escapeHtml(_coreT('client_app.drawer.label_last_error', null, 'LAST ERROR:'))} ${escapeHtml(evt.last_error)}</div>` : ''}
                </div>
                <div class="dh-code-viewer">
                    <div class="dh-code-viewer-head">
                        <span>${escapeHtml(_coreT('client_app.drawer.raw_payload_heading', null, 'RAW PAYLOAD'))}</span>
                        <div class="flex items-center gap-1.5">
                            <button type="button" id="dh-drawer-wrap-btn" class="dh-btn-ghost dh-btn-micro dh-touch" aria-pressed="true">${escapeHtml(_coreT('client_app.drawer.btn_wrap_on', null, '[WRAP: ON]'))}</button>
                            <button type="button" id="dh-drawer-copy-payload" class="dh-btn-ghost dh-btn-micro dh-touch" ${payloadTruncated ? 'data-copy-truncated="true"' : ''}>${escapeHtml(btnCopyLabel)}</button>
                        </div>
                    </div>
                    ${payloadTruncated ? `<div class="dh-badge dh-badge--muted dh-alert-banner w-full py-1.5 font-mono text-xs">${escapeHtml(_coreT('client_app.drawer.truncated_notice', null, 'PAYLOAD TRUNCATED — OPEN THE EVENT PAGE FOR THE FULL PAYLOAD'))}</div>` : ''}
                    <pre id="dh-drawer-payload-pre" class="dh-code-pre max-h-64" data-wrap="true">${highlightJson(rawPayload)}</pre>
                </div>
                <div class="dh-card overflow-hidden">
                    <div class="dh-hud-frame-head"><span class="dh-hud-frame-title">${escapeHtml(_coreT('client_app.drawer.headers_heading', null, 'HEADERS (AUTO-REDACTED)'))}</span></div>
                    <div class="overflow-x-auto">
                        <table class="dh-kv-table"><tbody>${headerRows}</tbody></table>
                    </div>
                </div>
                <div class="dh-card p-3.5 space-y-2">
                    <div class="font-mono text-xs uppercase tracking-wider text-slate-400">${escapeHtml(_coreT('client_app.drawer.attempt_history_heading', null, 'Attempt History'))}</div>
                    ${attemptRows}
                </div>
            `;

            // The body markup is new, so the toggles need a fresh binding pass.
            bindSecretToggles(body);

            // The code re-queries the body after the innerHTML rebuild. References to the old markup would be stale.
            const wrapBtn = body.querySelector('#dh-drawer-wrap-btn');
            const preEl = body.querySelector('#dh-drawer-payload-pre');
            wrapBtn?.addEventListener('click', () => {
                const next = preEl.getAttribute('data-wrap') !== 'true';
                preEl.setAttribute('data-wrap', String(next));
                wrapBtn.setAttribute('aria-pressed', String(next));
                wrapBtn.textContent = next
                    ? _coreT('client_app.drawer.btn_wrap_on', null, '[WRAP: ON]')
                    : _coreT('client_app.drawer.btn_wrap_off', null, '[WRAP: OFF]');
            });
            body.querySelector('#dh-drawer-copy-payload')?.addEventListener('click', (e) => {
                // Never silently copy a truncated payload: route the user to
                // the full event page instead.
                if (payloadTruncated) {
                    const btn = e.currentTarget;
                    if (btn) {
                        btn.textContent = _coreT('client_app.drawer.btn_truncated', null, '[TRUNCATED]');
                        window.setTimeout(() => { btn.textContent = _coreT('client_app.drawer.btn_copy', null, '[COPY]'); }, 1200);
                    }
                    return;
                }
                copyToClipboard(rawPayload, e.currentTarget);
            });

            meta.textContent = _coreT('client_app.drawer.meta_attempts', { count: attemptsDisplay }, `Attempts: ${attemptsDisplay}`);
            if (evt.is_duplicate) {
                replayBtn.disabled = true;
                replayBtn.textContent = _coreT('client_app.drawer.duplicate_no_replay', null, 'Duplicate Stub (No Replay)');
                replayBtn.onclick = null;
            } else {
                replayBtn.disabled = false;
                replayBtn.textContent = _coreT('client_app.drawer.replay_btn', null, 'Replay Event');
                replayBtn.onclick = async () => {
                    if (typeof window.replayEvent === 'function') {
                        const ok = await window.replayEvent(eventId, status === 'delivered');
                        if (ok) dialog.close();
                    }
                };
            }
        } catch (err) {
            // AbortError means a newer drawer open superseded this request.
            if (err && err.name === 'AbortError') return;
            body.innerHTML = `<div class="dh-badge dh-badge--crimson dh-alert-banner w-full py-3">${escapeHtml(err.message || _coreT('client_app.drawer.failed_fallback', null, 'Failed to load event'))}</div>`;
            meta.textContent = _coreT('client_app.drawer.error_meta', null, 'Error');
        }
    }

    // Global Cmd+K / Ctrl+K Command Palette
    function ensureCommandPalette() {
        let dialog = document.getElementById('dh-cmd-palette');
        if (dialog) return dialog;
        dialog = document.createElement('dialog');
        dialog.id = 'dh-cmd-palette';
        dialog.className = 'dh-cmd-palette';
        dialog.setAttribute('closedby', 'any');
        dialog.setAttribute('aria-label', _coreT('client_app.cmd.dialog_aria', null, 'Quick command palette'));
        dialog.innerHTML = `
            <div class="p-3 border-b border-white/10 flex items-center gap-2">
                <span class="font-mono text-xs text-cyan-400">&gt;_</span>
                <input id="dh-cmd-input" type="search" autocomplete="off" spellcheck="false"
                       aria-label="${escapeHtml(_coreT('client_app.cmd.input_aria', null, 'Search commands'))}"
                       placeholder="${escapeHtml(_coreT('client_app.cmd.placeholder', null, 'Jump to route, DLQ triage, endpoints, or event ID...'))}"
                       class="w-full bg-transparent text-sm text-white placeholder-slate-400 min-h-[36px]" />
                <kbd class="font-mono text-xs px-1.5 py-0.5 border border-white/15 rounded text-slate-400">${escapeHtml(_coreT('client_app.cmd.esc_kbd', null, 'ESC'))}</kbd>
            </div>
            <div id="dh-cmd-list" role="listbox" aria-label="${escapeHtml(_coreT('client_app.cmd.list_aria', null, 'Matching commands'))}" class="max-h-72 overflow-y-auto p-2 space-y-1"></div>
        `;
        document.body.appendChild(dialog);
        enableLightDismissFallback(dialog);
        return dialog;
    }

    function openCommandPalette() {
        const dialog = ensureCommandPalette();
        const input = dialog.querySelector('#dh-cmd-input');
        const list = dialog.querySelector('#dh-cmd-list');

        const baseCommands = [
            { label: _coreT('client_app.cmd.cmd_dashboard', null, 'Go to Live Dashboard'), hint: '/dashboard', action: () => { window.location.href = '/dashboard'; } },
            { label: _coreT('client_app.cmd.cmd_dlq', null, 'Open DLQ Triage Queue'), hint: 'status=dead_letter', action: () => { window.location.href = '/dashboard?status=dead_letter'; } },
            { label: _coreT('client_app.cmd.cmd_retrying', null, 'View Retrying Events'), hint: 'status=retrying', action: () => { window.location.href = '/dashboard?status=retrying'; } },
            { label: _coreT('client_app.cmd.cmd_endpoints', null, 'Manage Endpoints & API Keys'), hint: '/endpoints-ui', action: () => { window.location.href = '/endpoints-ui'; } },
            { label: _coreT('client_app.cmd.cmd_guide', null, 'Open Developer Guide'), hint: '/guide', action: () => { window.location.href = '/guide'; } },
            { label: 'English', hint: 'EN', action: () => switchLocalePreference('en') },
            { label: 'Español', hint: 'ES', action: () => switchLocalePreference('es') },
            { label: 'Français', hint: 'FR', action: () => switchLocalePreference('fr') },
            { label: 'Nederlands', hint: 'NL', action: () => switchLocalePreference('nl') },
        ];

        // Collect visible event IDs on current page for quick jump.
        // Deduplicate: rows appear both in the table and in WS-updated cells.
        const seenEventIds = new Set();
        const pageEvents = Array.from(document.querySelectorAll('[data-event-id]'))
            .map((el) => el.getAttribute('data-event-id'))
            .filter((id) => id && !seenEventIds.has(id) && seenEventIds.add(id))
            .slice(0, 8)
            .map((id) => ({
                label: _coreT('client_app.cmd.cmd_inspect_event', { id }, `Inspect Event ${id}`),
                hint: _coreT('client_app.cmd.hint_slide_over', null, 'Slide-over'),
                action: () => { dialog.close(); openEventDrawer(id); },
            }));

        const allItems = [...baseCommands, ...pageEvents];

        function updateSelection(items, nextIdx) {
            items.forEach((btn, idx) => {
                const selected = idx === nextIdx;
                btn.setAttribute('aria-selected', String(selected));
                if (selected) btn.scrollIntoView({ block: 'nearest' });
            });
        }

        function render(query) {
            const q = (query || '').trim().toLowerCase();
            const filtered = q
                ? allItems.filter((item) => item.label.toLowerCase().includes(q) || item.hint.toLowerCase().includes(q))
                : allItems;
            list.innerHTML = '';
            if (filtered.length === 0) {
                list.innerHTML = `<div class="px-3 py-4 font-mono text-xs text-slate-400 text-center">${escapeHtml(_coreT('client_app.cmd.no_matches', null, 'No matching commands'))}</div>`;
                return;
            }
            filtered.forEach((item, idx) => {
                const btn = document.createElement('button');
                btn.type = 'button';
                btn.className = 'dh-cmd-item';
                btn.setAttribute('role', 'option');
                btn.setAttribute('aria-selected', String(idx === 0));
                btn.innerHTML = `<span class="min-w-0 truncate">${escapeHtml(item.label)}</span><span class="shrink-0 text-xs text-slate-400">${escapeHtml(item.hint)}</span>`;
                btn.addEventListener('click', () => {
                    dialog.close();
                    item.action();
                });
                list.appendChild(btn);
            });
        }

        input.value = '';
        render('');
        input.oninput = () => render(input.value);
        input.onkeydown = (e) => {
            const items = Array.from(list.querySelectorAll('.dh-cmd-item'));
            if (!items.length) return;
            const currentIdx = Math.max(0, items.findIndex((el) => el.getAttribute('aria-selected') === 'true'));
            if (e.key === 'ArrowDown') {
                e.preventDefault();
                updateSelection(items, (currentIdx + 1) % items.length);
            } else if (e.key === 'ArrowUp') {
                e.preventDefault();
                updateSelection(items, (currentIdx - 1 + items.length) % items.length);
            } else if (e.key === 'Enter') {
                e.preventDefault();
                items[currentIdx]?.click();
            }
        };
        if (!dialog.open) dialog.showModal();
        input.focus();
    }

    // The shortcut works only on pages that render a palette trigger button.
    document.addEventListener('keydown', (e) => {
        if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
            if (document.getElementById('dh-cmd-trigger')) {
                e.preventDefault();
                openCommandPalette();
            }
        }
    });

    document.addEventListener('DOMContentLoaded', () => {
        try {
            // The flash message from reloadWithToast lives in sessionStorage. This read consumes it once.
            const raw = sessionStorage.getItem('dh_flash');
            if (raw) {
                sessionStorage.removeItem('dh_flash');
                const parsed = JSON.parse(raw);
                if (parsed && parsed.message) {
                    showToast(parsed.message, parsed.type || 'success');
                }
            }
        } catch (e) { /* Ignore storage errors. */ }

        bindSecretToggles(document);
        bindPasswordToggles(document);

        // Localize server-rendered <time data-dh-time> elements in the page locale.
        if (window.DeadHookI18n && typeof window.DeadHookI18n.hydrateTimeElements === 'function') {
            window.DeadHookI18n.hydrateTimeElements(document);
        }

        // Help tooltip viewport clamping and Escape dismissal (WCAG 1.4.13)
        document.querySelectorAll('.dh-help-btn').forEach((btn) => {
            const tip = btn.querySelector('.dh-help-tip');
            const clampTip = () => {
                btn.removeAttribute('data-dismissed');
                if (!tip) return;
                tip.style.setProperty('--dh-tip-shift', '0px');
                tip.style.top = '';
                tip.style.bottom = '';
                const rect = tip.getBoundingClientRect();
                if (!rect.width) return;
                let shift = 0;
                if (rect.left < 12) shift = 12 - rect.left;
                else if (rect.right > window.innerWidth - 12) shift = (window.innerWidth - 12) - rect.right;
                if (shift !== 0) tip.style.setProperty('--dh-tip-shift', `${Math.round(shift)}px`);
                // Flip the tooltip below the trigger when the top edge clips the viewport.
                if (rect.top < 12) {
                    tip.style.top = 'calc(100% + 8px)';
                    tip.style.bottom = 'auto';
                }
            };
            btn.addEventListener('mouseenter', clampTip);
            btn.addEventListener('focusin', clampTip);
            btn.addEventListener('mouseleave', () => btn.removeAttribute('data-dismissed'));
            btn.addEventListener('focusout', () => btn.removeAttribute('data-dismissed'));
        });
        document.addEventListener('keydown', (e) => {
            if (e.key === 'Escape') {
                document.querySelectorAll('.dh-help-btn:hover, .dh-help-btn:focus-within').forEach((btn) => {
                    btn.setAttribute('data-dismissed', 'true');
                });
                // Close any open language menu and restore focus to its summary trigger.
                document.querySelectorAll('.dh-lang-menu[open]').forEach((menu) => {
                    const summary = menu.querySelector('summary');
                    menu.removeAttribute('open');
                    if (summary && typeof summary.focus === 'function') {
                        summary.focus();
                    }
                });
            }
        });

        // Close open language menus when clicking outside.
        document.addEventListener('click', (e) => {
            const target = e.target instanceof Element ? e.target : null;
            document.querySelectorAll('.dh-lang-menu[open]').forEach((menu) => {
                if (!target || !menu.contains(target)) {
                    menu.removeAttribute('open');
                }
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
                    if (rawHref && !rawHref.includes('#')) {
                        switchLink.setAttribute('href', `${rawHref}${hash}`);
                    }
                }
                return;
            }
            const setLocaleBtn = target ? target.closest('[data-action="set-locale"]') : null;
            if (setLocaleBtn) {
                const nextLocale = setLocaleBtn.getAttribute('data-locale');
                if (nextLocale) {
                    switchLocalePreference(nextLocale);
                }
            }
        });

        document.getElementById('dh-cmd-trigger')?.addEventListener('click', openCommandPalette);
        document.getElementById('dh-cmd-trigger-mobile')?.addEventListener('click', openCommandPalette);

        // Pages can override the flow through window.handleLogout.
        // The fallback posts the logout call and replaces the location.
        // location.replace keeps the signed-in page out of the back history.
        document.querySelectorAll('[data-action="logout"]').forEach((btn) => {
            btn.addEventListener('click', async (e) => {
                e.preventDefault();
                if (typeof window.handleLogout === 'function') {
                    await window.handleLogout();
                } else {
                    await fetch('/auth/logout', { method: 'POST', headers: { 'X-Requested-With': 'XMLHttpRequest' } });
                    window.location.replace(getLocaleHomeUrl());
                }
            });
        });
        initCardSpotlights();
        initTabGliders();
    });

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

    // The single global object exposes the shared helpers to page scripts.
    window.DeadHookHud = {
        extractErrorMessage,
        readApiError,
        scramble,
        confirmModal,
        sanitizeNextPath,
        showSessionBanner,
        isSensitiveKey,
        maskSecret,
        bindSecretToggles,
        bindPasswordToggles,
        triggerShake,
        openEventDrawer,
        openCommandPalette,
        enableLightDismissFallback,
        highlightJson,
        syncTabGlider,
    };
})();
