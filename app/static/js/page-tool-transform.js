// DeadHook declarative JSON payload transform playground (mirrors app/services/transform.py).
(function () {
    const t = typeof window.dhT === 'function' ? window.dhT : (_k, _v, f) => f;

    const MAX_PATH_DEPTH = 12;
    const MAX_PATH_INDEX = 100;
    const FORBIDDEN_KEYS = new Set(['__proto__', 'constructor', 'prototype']);
    const JSON_TOKEN_RE = /"(?:\\.|[^\\"])*":?|\b(?:true|false|null)\b|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?/g;

    const PRESETS = {
        stripe: {
            payload: {
                id: 'evt_01JCPX9M2K8Q4V7N',
                type: 'charge.succeeded',
                data: {
                    object: {
                        id: 'ch_3Q9m2Kx4',
                        amount: 4900,
                        currency: 'usd',
                        billing_details: { email: 'alex@example.com' },
                        payment_method_details: { card: { last4: '4242', brand: 'visa' } },
                    },
                },
            },
            rules: [
                { action: 'extract_root', path: 'data.object' },
                { action: 'rename', from_path: 'id', to_path: 'charge_id' },
                { action: 'mask', path: 'billing_details.email', keep_last: 4 },
                { action: 'set', path: 'source', value: 'stripe_webhook' },
            ],
        },
        shopify: {
            payload: {
                id: 820982911946154500,
                email: 'buyer@example.com',
                total_price: '129.00',
                line_items: [{ sku: 'SKU-100', quantity: 2 }],
            },
            rules: [
                { action: 'mask', path: 'email', keep_last: 4 },
                { action: 'rename', from_path: 'line_items[0].sku', to_path: 'primary_sku' },
                { action: 'set', path: 'currency', value: 'USD' },
            ],
        },
        github: {
            payload: {
                ref: 'refs/heads/main',
                sender: { login: 'octocat', site_admin: false },
                repository: { full_name: 'acme/api', private: true },
            },
            rules: [
                { action: 'remove', path: 'sender.site_admin' },
                { action: 'rename', from_path: 'repository.full_name', to_path: 'repo' },
                { action: 'set', path: 'provider', value: 'github' },
            ],
        },
        pii: {
            payload: {
                customer_id: 'cus_123',
                ssn: '123-45-6789',
                card_number: '4242424242424242',
                debug_token: 'secret_999',
            },
            rules: [
                { action: 'mask', path: 'card_number', keep_last: 4 },
                { action: 'mask', path: 'ssn', keep_last: 2 },
                { action: 'remove', path: 'debug_token' },
            ],
        },
    };

    const inputEl = document.getElementById('tf-input');
    const rulesEl = document.getElementById('tf-rules');
    const outputEl = document.getElementById('tf-output');
    const statusEl = document.getElementById('tf-status');

    function parsePath(pathStr) {
        if (!pathStr || typeof pathStr !== 'string') return [];
        const normalized = pathStr.trim().replace(/\[(\d+)\]/g, '.$1');
        const parts = [];
        for (const rawTok of normalized.split('.')) {
            const tok = rawTok.trim();
            if (!tok) continue;
            if (/^\d+$/.test(tok)) {
                const idx = Number(tok);
                if (idx > MAX_PATH_INDEX) throw new Error(`Index ${idx} exceeds max ${MAX_PATH_INDEX}`);
                parts.push(idx);
            } else {
                if (FORBIDDEN_KEYS.has(tok)) throw new Error(`Forbidden key "${tok}" in path`);
                parts.push(tok);
            }
            if (parts.length > MAX_PATH_DEPTH) throw new Error(`Path depth exceeds ${MAX_PATH_DEPTH}`);
        }
        return parts;
    }

    function getPath(data, tokens) {
        let curr = data;
        for (const tok of tokens) {
            if (typeof tok === 'string' && curr && typeof curr === 'object' && !Array.isArray(curr) && Object.prototype.hasOwnProperty.call(curr, tok)) {
                curr = curr[tok];
            } else if (typeof tok === 'number' && Array.isArray(curr) && tok >= 0 && tok < curr.length) {
                curr = curr[tok];
            } else {
                return [false, null];
            }
        }
        return [true, curr];
    }

    function setPath(data, tokens, value) {
        if (!tokens.length) return value;
        if (!data || typeof data !== 'object') data = {};
        let curr = data;
        for (let i = 0; i < tokens.length - 1; i++) {
            const tok = tokens[i];
            const nextTok = tokens[i + 1];
            if (typeof tok === 'string' && !Array.isArray(curr)) {
                if (!Object.prototype.hasOwnProperty.call(curr, tok) || !curr[tok] || typeof curr[tok] !== 'object') {
                    curr[tok] = typeof nextTok === 'number' ? [] : {};
                }
                curr = curr[tok];
            } else if (typeof tok === 'number' && Array.isArray(curr)) {
                while (curr.length <= tok) curr.push(typeof nextTok === 'string' ? {} : []);
                curr = curr[tok];
            } else {
                return data;
            }
        }
        const last = tokens[tokens.length - 1];
        if (typeof last === 'string' && !Array.isArray(curr)) curr[last] = value;
        else if (typeof last === 'number' && Array.isArray(curr)) {
            while (curr.length <= last) curr.push(null);
            curr[last] = value;
        }
        return data;
    }

    function deletePath(data, tokens) {
        if (!tokens.length || !data || typeof data !== 'object') return false;
        let curr = data;
        for (let i = 0; i < tokens.length - 1; i++) {
            const tok = tokens[i];
            if (typeof tok === 'string' && curr && !Array.isArray(curr) && Object.prototype.hasOwnProperty.call(curr, tok)) {
                curr = curr[tok];
            } else if (typeof tok === 'number' && Array.isArray(curr) && tok >= 0 && tok < curr.length) {
                curr = curr[tok];
            } else {
                return false;
            }
        }
        const last = tokens[tokens.length - 1];
        if (typeof last === 'string' && curr && !Array.isArray(curr) && Object.prototype.hasOwnProperty.call(curr, last)) {
            delete curr[last];
            return true;
        }
        if (typeof last === 'number' && Array.isArray(curr) && last >= 0 && last < curr.length) {
            curr.splice(last, 1);
            return true;
        }
        return false;
    }

    function renderHighlightedJson(el, jsonText) {
        const text = String(jsonText);
        const frag = document.createDocumentFragment();
        let lastIndex = 0;
        JSON_TOKEN_RE.lastIndex = 0;
        let match;
        while ((match = JSON_TOKEN_RE.exec(text)) !== null) {
            if (match.index > lastIndex) {
                frag.appendChild(document.createTextNode(text.slice(lastIndex, match.index)));
            }
            const token = match[0];
            // Match the .dh-tok-* rules defined in deadhook.css.
            let cls = 'dh-tok-num';
            if (token.startsWith('"')) {
                cls = token.endsWith(':') ? 'dh-tok-key' : 'dh-tok-str';
            } else if (token === 'true' || token === 'false') {
                cls = 'dh-tok-bool';
            } else if (token === 'null') {
                cls = 'dh-tok-null';
            }
            const span = document.createElement('span');
            span.className = cls;
            span.textContent = token;
            frag.appendChild(span);
            lastIndex = match.index + token.length;
        }
        if (lastIndex < text.length) {
            frag.appendChild(document.createTextNode(text.slice(lastIndex)));
        }
        el.replaceChildren(frag);
    }

    function applyRules() {
        try {
            let data = JSON.parse(inputEl.value);
            const rules = JSON.parse(rulesEl.value);
            if (!Array.isArray(rules)) {
                throw new Error(t('client_tools.transform.err_rules', null, 'Rules must be a JSON array of rule objects.'));
            }
            for (const rule of rules) {
                if (!rule || typeof rule !== 'object') continue;
                const op = String(rule.action || rule.op || '').toLowerCase().trim();
                if (op === 'extract_root') {
                    const [found, val] = getPath(data, parsePath(rule.path));
                    if (found) data = val;
                } else if (op === 'rename') {
                    const fromTokens = parsePath(rule.from_path || rule.from);
                    const toTokens = parsePath(rule.to_path || rule.to);
                    const [found, val] = getPath(data, fromTokens);
                    if (found) {
                        deletePath(data, fromTokens);
                        data = setPath(data, toTokens, val);
                    }
                } else if (op === 'remove' || op === 'delete') {
                    deletePath(data, parsePath(rule.path));
                } else if (op === 'set' || op === 'insert') {
                    data = setPath(data, parsePath(rule.path), rule.value);
                } else if (op === 'mask') {
                    const tokens = parsePath(rule.path);
                    const [found, val] = getPath(data, tokens);
                    if (found && val !== null && val !== undefined) {
                        const s = String(val);
                        const keep = Number(rule.keep_last ?? rule.show_last ?? 0);
                        const masked = keep > 0 && s.length > keep ? '*'.repeat(s.length - keep) + s.slice(-keep) : (s.length > 0 ? '*'.repeat(s.length) : '***');
                        data = setPath(data, tokens, masked);
                    }
                } else {
                    outputEl.replaceChildren();
                    statusEl.className = 'dh-badge dh-badge--crimson dh-badge--wrap';
                    statusEl.textContent = t('client_tools.transform.err_unknown_action', { action: op || '(empty)' }, `Unsupported action "${op || '(empty)'}". Allowed: rename, remove, delete, mask, set, extract_root.`);
                    return;
                }
            }
            const formatted = JSON.stringify(data, null, 2);
            renderHighlightedJson(outputEl, formatted);
            statusEl.className = 'dh-badge dh-badge--emerald dh-badge--wrap';
            statusEl.textContent = t('client_tools.transform.ok', { count: rules.length }, `Transformed (${rules.length} rules applied)`);
        } catch (err) {
            // Clear the stale output so a red status never sits next to an
            // old valid transform result.
            outputEl.replaceChildren();
            statusEl.className = 'dh-badge dh-badge--crimson dh-badge--wrap';
            statusEl.textContent = t('client_tools.transform.err_json', { msg: err.message }, `Invalid JSON: ${err.message}`);
        }
    }

    function loadPreset(name) {
        const p = PRESETS[name];
        if (!p) return;
        document.querySelectorAll('[data-tf-preset]').forEach((btn) => {
            const active = btn.getAttribute('data-tf-preset') === name;
            btn.classList.toggle('dh-btn-primary', active);
            btn.classList.toggle('dh-btn-ghost', !active);
            btn.setAttribute('aria-pressed', String(active));
        });
        inputEl.value = JSON.stringify(p.payload, null, 2);
        rulesEl.value = JSON.stringify(p.rules, null, 2);
        applyRules();
        window.DeadHookHud?.syncTabGlider?.(document.querySelector('[data-tf-preset]')?.closest('.dh-tab-strip'));
    }

    document.querySelectorAll('[data-tf-preset]').forEach((btn) => {
        btn.addEventListener('click', () => loadPreset(btn.getAttribute('data-tf-preset')));
    });
    document.getElementById('tf-run-btn')?.addEventListener('click', applyRules);
    const copyOutBtn = document.getElementById('tf-copy-out');
    copyOutBtn?.addEventListener('click', () => {
        if (window.DeadHookHud?.copyToClipboard) window.DeadHookHud.copyToClipboard(outputEl.textContent, copyOutBtn);
    });

    loadPreset('stripe');
})();
