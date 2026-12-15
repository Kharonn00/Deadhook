// DeadHook exponential backoff & jitter calculator (mirrors app/config.py formula).
(function () {
    const t = typeof window.dhT === 'function' ? window.dhT : (_k, _v, f) => f;

    const retriesEl = document.getElementById('bo-retries');
    const baseEl = document.getElementById('bo-base');
    const maxEl = document.getElementById('bo-max');
    const jitterEl = document.getElementById('bo-jitter');
    const cbEl = document.getElementById('bo-cb');
    const tbody = document.getElementById('bo-tbody');
    const totalEl = document.getElementById('bo-total-window');
    const ceilingEl = document.getElementById('bo-ceiling-status');
    const cfgOut = document.getElementById('bo-config-out');
    const clampStatusEl = document.getElementById('bo-clamp-status');

    function fmtDuration(sec) {
        if (sec < 60) return `${Math.round(sec)}s`;
        if (sec < 3600) return `${(sec / 60).toFixed(1)}m`;
        return `${(sec / 3600).toFixed(2)}h`;
    }

    function recalculate() {
        // Defaults mirror app/config.py: 5.0s base, 3600s max, 0.25 jitter.
        // `|| fallback` would turn a legit 0 into the fallback, so test NaN.
        const rawRetries = Number(retriesEl.value);
        const rawBase = Number(baseEl.value);
        const rawMax = Number(maxEl.value);
        const rawJitter = Number(jitterEl.value);
        const rawCb = Number(cbEl.value);

        const maxRetries = Math.max(1, Math.min(20, Number.isFinite(rawRetries) ? rawRetries : 5));
        const tBase = Math.max(1, Math.min(300, Number.isFinite(rawBase) ? rawBase : 5));
        const tMax = Math.max(10, Math.min(86400, Number.isFinite(rawMax) ? rawMax : 3600));
        const jitter = Math.max(0, Math.min(1, Number.isFinite(rawJitter) ? rawJitter : 0.25));
        const cbThresh = Math.max(1, Math.min(50, Number.isFinite(rawCb) ? rawCb : 5));

        // Out-of-range inputs are clamped silently by the HTML min/max and
        // the JS bounds; surface exactly what was adjusted.
        if (clampStatusEl) {
            const clamped = [];
            if (Number.isFinite(rawRetries) && maxRetries !== rawRetries) clamped.push('max_retries');
            if (Number.isFinite(rawBase) && tBase !== rawBase) clamped.push('t_base');
            if (Number.isFinite(rawMax) && tMax !== rawMax) clamped.push('t_max');
            if (Number.isFinite(rawJitter) && jitter !== rawJitter) clamped.push('jitter');
            if (Number.isFinite(rawCb) && cbThresh !== rawCb) clamped.push('circuit_breaker');
            if (clamped.length) {
                clampStatusEl.textContent = t('client_tools.backoff.clamped', { fields: clamped.join(', ') }, `Adjusted to valid range: ${clamped.join(', ')}`);
                clampStatusEl.hidden = false;
            } else {
                clampStatusEl.textContent = '';
                clampStatusEl.hidden = true;
            }
        }

        let cumMax = 0;
        const rows = [];
        for (let attempt = 1; attempt <= maxRetries; attempt++) {
            const rawDelay = Math.min(tMax, tBase * Math.pow(2, attempt - 1));
            // The dispatcher floors every final delay at 1.0s.
            const minDelay = Math.max(1, rawDelay * (1 - jitter));
            const maxDelay = Math.max(1, rawDelay * (1 + jitter));
            cumMax += maxDelay;

            const notes = [];
            if (attempt === cbThresh) notes.push(t('client_tools.backoff.cb_trip', null, 'Trips Circuit Breaker'));
            if (cumMax > 86400) notes.push(t('client_tools.backoff.exceeds_24h', null, 'Exceeds 24h ceiling (auto-DLQ)'));

            rows.push({ attempt, rawDelay, minDelay, maxDelay, cumMax, notes: notes.join(' · ') || 'OK' });
        }

        const thLabels = Array.from(
            (tbody.closest('table') || document).querySelectorAll('thead th')
        ).map((th) => th.textContent.trim());

        tbody.replaceChildren(...rows.map((r) => {
            const tr = document.createElement('tr');
            const c1 = document.createElement('td'); c1.className = 'p-3 font-semibold text-white'; c1.textContent = `#${r.attempt}`;
            const c2 = document.createElement('td'); c2.className = 'p-3'; c2.textContent = fmtDuration(r.rawDelay);
            const c3 = document.createElement('td'); c3.className = 'p-3 text-cyan-300'; c3.textContent = `${fmtDuration(r.minDelay)} – ${fmtDuration(r.maxDelay)}`;
            const c4 = document.createElement('td'); c4.className = 'p-3'; c4.textContent = fmtDuration(r.cumMax);
            const c5 = document.createElement('td'); c5.className = 'p-3 text-slate-300'; c5.textContent = r.notes;
            // data-label powers the .dh-table--responsive card mode on mobile.
            [c1, c2, c3, c4, c5].forEach((td, i) => {
                if (thLabels[i]) td.setAttribute('data-label', thLabels[i]);
            });
            tr.append(c1, c2, c3, c4, c5);
            return tr;
        }));

        totalEl.textContent = fmtDuration(cumMax);
        const within = cumMax <= 86400;
        ceilingEl.textContent = within
            ? t('client_tools.backoff.within_24h', null, 'Within 24h ceiling')
            : t('client_tools.backoff.exceeds_24h', null, 'Exceeds 24h ceiling (auto-DLQ)');
        ceilingEl.className = 'text-xl font-bold font-mono mt-1 ' + (within ? 'text-emerald-300' : 'text-amber-300');

        // Emit the real app/config.py setting names, not invented keys.
        cfgOut.textContent = JSON.stringify({
            DEFAULT_BASE_RETRY_DELAY_SEC: tBase,
            DEFAULT_MAX_RETRY_DELAY_SEC: tMax,
            DEFAULT_RETRY_JITTER_RATIO: jitter,
            CIRCUIT_FAILURE_THRESHOLD: cbThresh,
        }, null, 2);
    }

    [retriesEl, baseEl, maxEl, jitterEl, cbEl].forEach((el) => {
        el?.addEventListener('input', recalculate);
    });
    const copyCfgBtn = document.getElementById('bo-copy-cfg');
    copyCfgBtn?.addEventListener('click', () => {
        if (window.DeadHookHud?.copyToClipboard) window.DeadHookHud.copyToClipboard(cfgOut.textContent, copyCfgBtn);
    });

    recalculate();
})();
