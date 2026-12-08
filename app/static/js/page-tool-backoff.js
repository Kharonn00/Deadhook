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

    function fmtDuration(sec) {
        if (sec < 60) return `${Math.round(sec)}s`;
        if (sec < 3600) return `${(sec / 60).toFixed(1)}m`;
        return `${(sec / 3600).toFixed(2)}h`;
    }

    function recalculate() {
        const maxRetries = Math.max(1, Math.min(20, Number(retriesEl.value) || 5));
        const tBase = Math.max(1, Math.min(300, Number(baseEl.value) || 10));
        const tMax = Math.max(10, Math.min(86400, Number(maxEl.value) || 3600));
        const jitter = Math.max(0, Math.min(1, Number(jitterEl.value) || 0));
        const cbThresh = Math.max(1, Math.min(50, Number(cbEl.value) || 5));

        let cumMax = 0;
        const rows = [];
        for (let attempt = 1; attempt <= maxRetries; attempt++) {
            const rawDelay = Math.min(tMax, tBase * Math.pow(2, attempt - 1));
            const minDelay = rawDelay * (1 - jitter);
            const maxDelay = rawDelay * (1 + jitter);
            cumMax += maxDelay;

            const notes = [];
            if (attempt === cbThresh) notes.push(t('client_tools.backoff.cb_trip', null, 'Trips Circuit Breaker'));
            if (cumMax > 86400) notes.push(t('client_tools.backoff.exceeds_24h', null, 'Exceeds 24h ceiling (auto-DLQ)'));

            rows.push({ attempt, rawDelay, minDelay, maxDelay, cumMax, notes: notes.join(' · ') || 'OK' });
        }

        tbody.replaceChildren(...rows.map((r) => {
            const tr = document.createElement('tr');
            const c1 = document.createElement('td'); c1.className = 'p-3 font-semibold text-white'; c1.textContent = `#${r.attempt}`;
            const c2 = document.createElement('td'); c2.className = 'p-3'; c2.textContent = fmtDuration(r.rawDelay);
            const c3 = document.createElement('td'); c3.className = 'p-3 text-cyan-300'; c3.textContent = `${fmtDuration(r.minDelay)} – ${fmtDuration(r.maxDelay)}`;
            const c4 = document.createElement('td'); c4.className = 'p-3'; c4.textContent = fmtDuration(r.cumMax);
            const c5 = document.createElement('td'); c5.className = 'p-3 text-slate-300'; c5.textContent = r.notes;
            tr.append(c1, c2, c3, c4, c5);
            return tr;
        }));

        totalEl.textContent = fmtDuration(cumMax);
        const within = cumMax <= 86400;
        ceilingEl.textContent = within
            ? t('client_tools.backoff.within_24h', null, 'Within 24h ceiling')
            : t('client_tools.backoff.exceeds_24h', null, 'Exceeds 24h ceiling (auto-DLQ)');
        ceilingEl.className = 'text-xl font-bold font-mono mt-1 ' + (within ? 'text-emerald-300' : 'text-amber-300');

        cfgOut.textContent = JSON.stringify({
            max_retries: maxRetries,
            retry_base_sec: tBase,
            retry_max_sec: tMax,
            jitter_ratio: jitter,
            circuit_breaker_failure_threshold: cbThresh,
        }, null, 2);
    }

    [retriesEl, baseEl, maxEl, jitterEl, cbEl].forEach((el) => {
        el?.addEventListener('input', recalculate);
    });
    document.getElementById('bo-copy-cfg')?.addEventListener('click', () => {
        if (window.DeadHookHud?.copyToClipboard) window.DeadHookHud.copyToClipboard(cfgOut.textContent);
    });

    recalculate();
})();
