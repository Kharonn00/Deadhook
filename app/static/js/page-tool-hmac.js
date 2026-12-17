// DeadHook interactive multi-provider HMAC verifier & generator (100% client-side Web Crypto).
(function () {
    const t = typeof window.dhT === 'function' ? window.dhT : (_k, _v, f) => f;

    const SAMPLES = {
        stripe: {
            headerName: 'Stripe-Signature',
            urlVisible: false,
            payload: JSON.stringify({
                id: 'evt_01JCPX9M2K8Q4V7N',
                type: 'invoice.payment_failed',
                data: { object: { customer: 'cus_Q9m2Kx4Lp8', amount_due: 4900 } },
            }, null, 2),
        },
        shopify: {
            headerName: 'X-Shopify-Hmac-Sha256',
            urlVisible: false,
            payload: JSON.stringify({
                id: 820982911946154500,
                topic: 'orders/create',
                total_price: '129.00',
                currency: 'USD',
            }, null, 2),
        },
        github: {
            headerName: 'X-Hub-Signature-256',
            urlVisible: false,
            payload: JSON.stringify({
                ref: 'refs/heads/main',
                repository: { full_name: 'acme/api-gateway' },
            }, null, 2),
        },
        twilio: {
            headerName: 'X-Twilio-Signature',
            urlVisible: true,
            payload: 'AccountSid=AC123456&MessageSid=SM987654&SmsStatus=delivered&To=%2B15551234567',
        },
        deadhook: {
            headerName: 'X-DeadHook-Signature',
            urlVisible: false,
            payload: JSON.stringify({
                event: 'order.settled',
                amount: 4900,
                currency: 'USD',
            }, null, 2),
        },
    };

    let currentProvider = 'stripe';
    let currentMode = 'verify';

    const params = new URLSearchParams(window.location.search);
    const reqProv = (params.get('provider') || '').toLowerCase();
    if (Object.prototype.hasOwnProperty.call(SAMPLES, reqProv)) {
        currentProvider = reqProv;
    }

    const secretInput = document.getElementById('hmac-secret');
    const headerInput = document.getElementById('hmac-header');
    const headerNameEl = document.getElementById('hmac-header-name');
    const headerWrap = document.getElementById('hmac-header-wrap');
    const urlWrap = document.getElementById('hmac-url-wrap');
    const urlInput = document.getElementById('hmac-url');
    const payloadInput = document.getElementById('hmac-payload');
    const statusBadge = document.getElementById('hmac-status-badge');
    const expectedOut = document.getElementById('hmac-expected-out');
    const curlOut = document.getElementById('hmac-curl-out');

    const enc = new TextEncoder();

    async function hmacBytes(algo, secret, messageBytes) {
        const key = await crypto.subtle.importKey(
            'raw',
            enc.encode(secret),
            { name: 'HMAC', hash: algo },
            false,
            ['sign']
        );
        const sig = await crypto.subtle.sign('HMAC', key, messageBytes);
        return new Uint8Array(sig);
    }

    function toHex(bytes) {
        return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
    }

    function toBase64(bytes) {
        let bin = '';
        bytes.forEach((b) => { bin += String.fromCharCode(b); });
        return btoa(bin);
    }

    function parseTwilioParams(rawBody) {
        // Returns null when a pair contains malformed percent-encoding so the
        // caller can warn instead of silently mis-signing the payload.
        const pairs = [];
        if (!rawBody) return '';
        const trimmed = rawBody.trim();
        if (trimmed.startsWith('{') || trimmed.startsWith('[') || !rawBody.includes('=')) {
            return '';
        }
        const safeDecode = (raw) => {
            try {
                return decodeURIComponent(raw.replace(/\+/g, ' '));
            } catch (_) {
                // A raw '%' crashes decodeURIComponent; surface it, never throw.
                return null;
            }
        };
        for (const chunk of rawBody.split('&')) {
            if (!chunk) continue;
            const eq = chunk.indexOf('=');
            const rawK = eq === -1 ? chunk : chunk.slice(0, eq);
            const rawV = eq === -1 ? '' : chunk.slice(eq + 1);
            const k = safeDecode(rawK);
            const v = safeDecode(rawV);
            if (k === null || v === null) return null;
            pairs.push([k, v]);
        }
        pairs.sort((a, b) => (a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0));
        return pairs.map(([k, v]) => k + v).join('');
    }

    function stripControlChars(s) {
        return String(s ?? '').replace(/[\x00-\x1f\x7f]/g, '');
    }

    function shellSingleQuote(s) {
        return "'" + String(s ?? '').replace(/'/g, "'\\''") + "'";
    }

    function parseTimestampedHeader(raw) {
        const out = { t: null, v1: [] };
        for (const part of String(raw || '').split(',')) {
            const item = part.trim();
            if (item.startsWith('t=')) {
                const rawTs = item.slice(2).trim();
                if (/^\d+$/.test(rawTs)) {
                    out.t = rawTs;
                }
            } else if (item.startsWith('v1=')) {
                out.v1.push(item.slice(3).trim());
            }
        }
        return out;
    }

    function safeEqual(a, b) {
        if (typeof a !== 'string' || typeof b !== 'string' || a.length !== b.length) return false;
        let diff = 0;
        for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
        return diff === 0;
    }

    function setStatus(kind, text) {
        statusBadge.textContent = text;
        statusBadge.className = 'dh-badge dh-badge--wrap ' + (
            kind === 'ok' ? 'dh-badge--emerald'
            : kind === 'warn' ? 'dh-badge--amber'
            : kind === 'err' ? 'dh-badge--crimson'
            : 'dh-badge--muted'
        );
    }

    async function computeAndRender(seedSampleHeader = false) {
        const secret = secretInput.value || '';
        const body = payloadInput.value || '';
        if (!secret) {
            setStatus('err', t('client_tools.hmac.missing_secret', null, 'Enter a signing secret to compute the HMAC.'));
            // Clear stale output so a red status never sits next to an old
            // valid signature.
            expectedOut.textContent = '';
            curlOut.textContent = '';
            return;
        }

        const nowSec = Math.floor(Date.now() / 1000);
        let expectedHeader = '';
        let match = false;
        let skewWarn = false;

        if (currentProvider === 'stripe' || currentProvider === 'deadhook') {
            const parsedHeader = parseTimestampedHeader(headerInput.value);
            const ts = (currentMode === 'verify' && !seedSampleHeader && parsedHeader.t && /^\d+$/.test(parsedHeader.t))
                ? parsedHeader.t
                : String(nowSec);
            const prefix = currentProvider === 'deadhook' ? `t=${ts}.` : `${ts}.`;
            const mac = await hmacBytes('SHA-256', secret, enc.encode(prefix + body));
            const digest = toHex(mac);
            expectedHeader = `t=${ts},v1=${digest}`;
            if (seedSampleHeader) {
                // Seed the sample header BEFORE verifying: the pre-seed parse
                // is stale by definition and always rendered INVALID.
                headerInput.value = expectedHeader;
            }
            if (currentMode === 'verify') {
                const verifyParsed = parseTimestampedHeader(headerInput.value);
                const tsNum = Number(ts);
                match = Boolean(verifyParsed.t) && verifyParsed.v1.some((sig) => safeEqual(sig, digest));
                skewWarn = !Number.isFinite(tsNum) || Math.abs(nowSec - tsNum) > 300;
            }
        } else if (currentProvider === 'shopify') {
            const mac = await hmacBytes('SHA-256', secret, enc.encode(body));
            expectedHeader = toBase64(mac);
            if (seedSampleHeader) headerInput.value = expectedHeader;
            if (currentMode === 'verify') match = safeEqual(headerInput.value.trim(), expectedHeader);
        } else if (currentProvider === 'github') {
            const mac = await hmacBytes('SHA-256', secret, enc.encode(body));
            expectedHeader = 'sha256=' + toHex(mac);
            if (seedSampleHeader) headerInput.value = expectedHeader;
            if (currentMode === 'verify') match = safeEqual(headerInput.value.trim(), expectedHeader);
        } else if (currentProvider === 'twilio') {
            const fullUrl = (urlInput.value || '').trim();
            const paramStr = parseTwilioParams(body);
            if (paramStr === null) {
                // Malformed percent-encoding (e.g. a raw '%'): warn and clear
                // stale output instead of signing a silently wrong string.
                setStatus('warn', t('client_tools.hmac.malformed_encoding', null, 'WARNING // MALFORMED PERCENT-ENCODING IN BODY'));
                expectedOut.textContent = '';
                curlOut.textContent = '';
                return;
            }
            const mac = await hmacBytes('SHA-1', secret, enc.encode(fullUrl + paramStr));
            expectedHeader = toBase64(mac);
            if (seedSampleHeader) headerInput.value = expectedHeader;
            if (currentMode === 'verify') match = safeEqual(headerInput.value.trim(), expectedHeader);
        }

        expectedOut.textContent = `${SAMPLES[currentProvider].headerName}: ${expectedHeader}`;
        const ct = currentProvider === 'twilio' ? 'application/x-www-form-urlencoded' : 'application/json';
        // Sign and send the EXACT same bytes: --data-binary preserves
        // newlines, and the curl URL matches the URL that was signed.
        // Single-quote all shell arguments and strip ASCII control chars from
        // URL and header inputs to prevent copy-paste shell injection.
        const rawCurlUrl = currentProvider === 'twilio' && (urlInput.value || '').trim()
            ? (urlInput.value || '').trim()
            : `https://deadhook.dev/wh/${currentProvider}-test`;
        const curlUrl = stripControlChars(rawCurlUrl);
        const safeContentType = stripControlChars(`Content-Type: ${ct}`);
        const safeSigHeader = stripControlChars(`${SAMPLES[currentProvider].headerName}: ${expectedHeader}`);
        const safeBody = String(body).replace(/\0/g, '');
        curlOut.textContent = `curl -X POST ${shellSingleQuote(curlUrl)} \\\n  -H ${shellSingleQuote(safeContentType)} \\\n  -H ${shellSingleQuote(safeSigHeader)} \\\n  --data-binary ${shellSingleQuote(safeBody)}`;

        if (currentMode === 'generate') {
            setStatus('ok', t('client_tools.hmac.generated', null, 'GENERATED // READY TO SEND'));
        } else if (!headerInput.value.trim()) {
            setStatus('err', t('client_tools.hmac.missing_header', null, 'Enter a signature header value to verify.'));
        } else if (match && skewWarn) {
            setStatus('warn', t('client_tools.hmac.valid_expired', null, 'CRYPTO MATCH // TIMESTAMP >300s'));
        } else if (match) {
            setStatus('ok', t('client_tools.hmac.valid', null, 'VALID // SIGNATURE MATCH'));
        } else {
            setStatus('err', t('client_tools.hmac.invalid', null, 'INVALID // SIGNATURE MISMATCH'));
        }
    }

    function selectProvider(prov) {
        currentProvider = prov;
        const spec = SAMPLES[prov];
        document.querySelectorAll('[data-hmac-provider]').forEach((btn) => {
            const active = btn.getAttribute('data-hmac-provider') === prov;
            btn.classList.toggle('dh-btn-primary', active);
            btn.classList.toggle('dh-btn-ghost', !active);
            btn.setAttribute('aria-pressed', String(active));
        });
        headerNameEl.textContent = spec.headerName;
        urlWrap.hidden = !spec.urlVisible;
        payloadInput.value = spec.payload;
        computeAndRender(true);
        window.DeadHookHud?.syncTabGlider?.(document.querySelector('[data-hmac-provider]')?.closest('.dh-tab-strip'));
    }

    function selectMode(mode) {
        currentMode = mode;
        document.querySelectorAll('[data-hmac-mode]').forEach((btn) => {
            const active = btn.getAttribute('data-hmac-mode') === mode;
            btn.classList.toggle('dh-btn-primary', active);
            btn.classList.toggle('dh-btn-ghost', !active);
            btn.setAttribute('aria-pressed', String(active));
        });
        headerWrap.hidden = mode === 'generate';
        document.getElementById('hmac-secret-wrap')?.classList.toggle('md:col-span-2', mode === 'generate');
        computeAndRender(false);
        window.DeadHookHud?.syncTabGlider?.(document.querySelector('[data-hmac-mode]')?.closest('.dh-tab-strip'));
    }

    document.querySelectorAll('[data-hmac-provider]').forEach((btn) => {
        btn.addEventListener('click', () => selectProvider(btn.getAttribute('data-hmac-provider')));
    });
    document.querySelectorAll('[data-hmac-mode]').forEach((btn) => {
        btn.addEventListener('click', () => selectMode(btn.getAttribute('data-hmac-mode')));
    });
    document.getElementById('hmac-sample-btn')?.addEventListener('click', () => selectProvider(currentProvider));
    document.getElementById('hmac-run-btn')?.addEventListener('click', () => computeAndRender(false));
    const copyExpBtn = document.getElementById('hmac-copy-expected');
    copyExpBtn?.addEventListener('click', () => {
        if (window.DeadHookHud?.copyToClipboard) window.DeadHookHud.copyToClipboard(expectedOut.textContent, copyExpBtn);
    });
    const copyCurlBtn = document.getElementById('hmac-copy-curl');
    copyCurlBtn?.addEventListener('click', () => {
        if (window.DeadHookHud?.copyToClipboard) window.DeadHookHud.copyToClipboard(curlOut.textContent, copyCurlBtn);
    });

    selectProvider(currentProvider);
})();
