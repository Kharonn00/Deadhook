// DeadHook page script for event_detail.html
// Extracted verbatim from the inline <script> in this template (Wave 3
// externalization). Jinja {# ... #} comments were stripped; everything
// else is byte-identical. Classic script (no defer/module): ordering vs
// app-core.js is preserved by its position in the template body.
    (function () {
        const t = typeof window.dhT === 'function' ? window.dhT : (_k, v, f) => {
            if (typeof f !== 'string') return '';
            if (!v) return f;
            return f.replace(/\{([a-zA-Z0-9_]+)\}/g, (m, k) => (v[k] !== undefined ? String(v[k]) : m));
        };
        const tn = typeof window.dhTn === 'function' ? window.dhTn : (_k, count, v, f) => {
            const tpl = (f && typeof f === 'object') ? (count === 1 ? f.one : f.other) : String(f || '');
            return tpl.replace(/\{([a-zA-Z0-9_]+)\}/g, (m, k) => (k === 'count' ? String(count) : (v && v[k] !== undefined ? String(v[k]) : m)));
        };
        const i18n = window.DeadHookI18n;
        const rawSrcEl = document.getElementById('raw-payload-source');
        const transSrcEl = document.getElementById('transformed-payload-source');
        const linesTbody = document.getElementById('payload-lines-tbody');
        const rawBtn = document.getElementById('payload-raw-btn');
        const prettyBtn = document.getElementById('payload-pretty-btn');
        const diffBtn = document.getElementById('payload-diff-btn');
        const copyBtn = document.getElementById('copy-payload-btn');
        const diffLegend = document.getElementById('payload-diff-legend');
        const diffNote = document.getElementById('payload-diff-note');

        const exactRawText = rawSrcEl ? JSON.parse(rawSrcEl.textContent || '""') : '';
        const transformedRawText = transSrcEl ? JSON.parse(transSrcEl.textContent || 'null') : null;

        let prettyText = null;
        try {
            prettyText = JSON.stringify(JSON.parse(exactRawText), null, 2);
        } catch (e) {
            if (prettyBtn) {
                prettyBtn.disabled = true;
                prettyBtn.title = t('client_app.event_detail.invalid_json_title', null, 'Payload is not valid JSON');
            }
        }

        let transformedPrettyText = transformedRawText;
        if (transformedRawText !== null) {
            try {
                transformedPrettyText = JSON.stringify(JSON.parse(transformedRawText), null, 2);
            } catch (e) {
                transformedPrettyText = transformedRawText;
            }
        }

        // Compute line-level LCS diff capped at 2,000 lines total.
        function computeLineDiff(leftLines, rightLines) {
            const m = leftLines.length;
            const n = rightLines.length;
            if (m + n > 2000) {
                return null;
            }
            const dp = Array.from({ length: m + 1 }, () => new Uint16Array(n + 1));
            for (let i = m - 1; i >= 0; i--) {
                for (let j = n - 1; j >= 0; j--) {
                    dp[i][j] = leftLines[i] === rightLines[j]
                        ? dp[i + 1][j + 1] + 1
                        : Math.max(dp[i + 1][j], dp[i][j + 1]);
                }
            }
            const ops = [];
            let i = 0;
            let j = 0;
            while (i < m && j < n) {
                if (leftLines[i] === rightLines[j]) {
                    ops.push({ type: 'eq', text: leftLines[i], ln: i + 1, rn: j + 1 });
                    i++; j++;
                } else if (dp[i + 1][j] >= dp[i][j + 1]) {
                    ops.push({ type: 'del', text: leftLines[i], ln: i + 1, rn: '' });
                    i++;
                } else {
                    ops.push({ type: 'add', text: rightLines[j], ln: '', rn: j + 1 });
                    j++;
                }
            }
            while (i < m) { ops.push({ type: 'del', text: leftLines[i], ln: i + 1, rn: '' }); i++; }
            while (j < n) { ops.push({ type: 'add', text: rightLines[j], ln: '', rn: j + 1 }); j++; }
            return ops;
        }

        function renderLineTable(text, useJsonTokens) {
            if (!linesTbody) return;
            const lines = String(text || '').split('\n');
            const frag = document.createDocumentFragment();
            lines.forEach((line, idx) => {
                const tr = document.createElement('tr');
                const tdNum = document.createElement('td');
                tdNum.className = 'dh-line-num';
                tdNum.textContent = String(idx + 1);
                const tdCode = document.createElement('td');
                tdCode.className = 'dh-line-code';
                if (useJsonTokens) {
                    const highlighted = window.DeadHookHud?.highlightJson
                        ? window.DeadHookHud.highlightJson(line, false)
                        : escapeHtml(line);
                    tdCode.innerHTML = highlighted || ' ';
                } else {
                    tdCode.textContent = line || ' ';
                }
                tr.appendChild(tdNum);
                tr.appendChild(tdCode);
                frag.appendChild(tr);
            });
            linesTbody.replaceChildren(frag);
        }

        function renderDiffView() {
            if (!linesTbody || transformedRawText === null) return;
            const leftText = prettyText !== null ? prettyText : exactRawText;
            const rightText = transformedPrettyText !== null ? transformedPrettyText : transformedRawText;
            const leftLines = leftText.split('\n');
            const rightLines = rightText.split('\n');
            const ops = computeLineDiff(leftLines, rightLines);

            if (ops === null) {
                if (diffNote) diffNote.textContent = t('client_app.event_detail.diff_fallback_note', null, 'Large payload fallback: side-by-side comparison');
                const tr = document.createElement('tr');
                const td = document.createElement('td');
                td.colSpan = 2;
                td.className = 'p-3';
                td.innerHTML = `
                    <div class="dh-diff-split">
                        <div class="p-2 border border-rose-500/30 bg-black/70 overflow-auto max-h-80">
                            <div class="font-mono text-xs text-rose-300 mb-1">${escapeHtml(t('client_app.event_detail.diff_inbound_raw', null, '[INBOUND RAW]'))}</div>
                            <pre class="font-mono text-xs text-slate-300 whitespace-pre-wrap">${escapeHtml(leftText)}</pre>
                        </div>
                        <div class="p-2 border border-cyan-500/30 bg-black/70 overflow-auto max-h-80">
                            <div class="font-mono text-xs text-cyan-300 mb-1">${escapeHtml(t('client_app.event_detail.diff_transformed_outbound', null, '[TRANSFORMED OUTBOUND]'))}</div>
                            <pre class="font-mono text-xs text-slate-200 whitespace-pre-wrap">${escapeHtml(rightText)}</pre>
                        </div>
                    </div>
                `;
                tr.appendChild(td);
                linesTbody.replaceChildren(tr);
                return;
            }

            const changeCount = ops.filter((o) => o.type !== 'eq').length;
            if (diffNote) {
                diffNote.textContent = tn(
                    'client_app.event_detail.diff_line_changes',
                    changeCount,
                    { count: i18n ? i18n.formatNumber(changeCount) : changeCount },
                    { one: '{count} line change', other: '{count} line changes' }
                );
            }
            const frag = document.createDocumentFragment();
            ops.forEach((op) => {
                const tr = document.createElement('tr');
                if (op.type === 'del') tr.className = 'dh-diff-del';
                else if (op.type === 'add') tr.className = 'dh-diff-add';
                const tdNum = document.createElement('td');
                tdNum.className = 'dh-line-num';
                tdNum.textContent = op.type === 'del' ? `-${op.ln}` : (op.type === 'add' ? `+${op.rn}` : String(op.ln));
                const tdCode = document.createElement('td');
                tdCode.className = 'dh-line-code';
                const prefix = op.type === 'del' ? '- ' : (op.type === 'add' ? '+ ' : '  ');
                tdCode.textContent = prefix + op.text;
                tr.appendChild(tdNum);
                tr.appendChild(tdCode);
                frag.appendChild(tr);
            });
            linesTbody.replaceChildren(frag);
        }

        let currentMode = 'raw';
        function setMode(mode) {
            currentMode = mode;
            if (rawBtn) rawBtn.setAttribute('aria-pressed', String(mode === 'raw'));
            if (prettyBtn) prettyBtn.setAttribute('aria-pressed', String(mode === 'pretty'));
            if (diffBtn) diffBtn.setAttribute('aria-pressed', String(mode === 'diff'));
            if (diffLegend) diffLegend.hidden = mode !== 'diff';

            if (mode === 'pretty' && prettyText !== null) {
                renderLineTable(prettyText, true);
            } else if (mode === 'diff' && transformedRawText !== null) {
                renderDiffView();
            } else {
                renderLineTable(exactRawText, false);
            }
            window.DeadHookHud?.syncTabGlider?.(rawBtn?.closest('.dh-tab-strip'));
        }

        if (rawBtn) rawBtn.addEventListener('click', () => setMode('raw'));
        if (prettyBtn) prettyBtn.addEventListener('click', () => setMode('pretty'));
        if (diffBtn) diffBtn.addEventListener('click', () => setMode('diff'));

        if (copyBtn) {
            copyBtn.addEventListener('click', () => {
                const textToCopy = currentMode === 'pretty' && prettyText !== null
                    ? prettyText
                    : (currentMode === 'diff' && transformedRawText !== null ? transformedRawText : exactRawText);
                copyToClipboard(textToCopy, copyBtn);
            });
        }

        const wrapBtn = document.getElementById('wrap-payload-btn');
        const codeTable = document.getElementById('payload-code-table');
        if (wrapBtn && codeTable) {
            wrapBtn.addEventListener('click', () => {
                const isWrapped = wrapBtn.getAttribute('aria-pressed') === 'true';
                const nextWrapped = !isWrapped;
                wrapBtn.setAttribute('aria-pressed', String(nextWrapped));
                wrapBtn.textContent = nextWrapped
                    ? t('client_app.event_detail.btn_wrap_on', null, '[WRAP: ON]')
                    : t('client_app.event_detail.btn_wrap_off', null, '[WRAP: OFF]');
                codeTable.classList.toggle('dh-code-table--nowrap', !nextWrapped);
            });
        }

        setMode('raw');

        // Master reveal/mask toggle for inbound header secrets.
        const masterSecretBtn = document.getElementById('toggle-all-secrets');
        if (masterSecretBtn) {
            masterSecretBtn.addEventListener('click', () => {
                const shouldReveal = masterSecretBtn.getAttribute('aria-pressed') !== 'true';
                masterSecretBtn.setAttribute('aria-pressed', String(shouldReveal));
                masterSecretBtn.textContent = shouldReveal
                    ? t('client_app.event_detail.btn_mask_all', null, '[MASK ALL]')
                    : t('client_app.event_detail.btn_reveal_all', null, '[REVEAL ALL SECRETS]');
                document.querySelectorAll('#headers-kv-table [data-secret-toggle]').forEach((btn) => {
                    const isPressed = btn.getAttribute('aria-pressed') === 'true';
                    if (isPressed !== shouldReveal) {
                        btn.click();
                    }
                });
            });
        }

        // Delivery attempt response diff against the previous attempt.
        const attemptArticles = Array.from(document.querySelectorAll('[data-attempt-index]'));
        document.querySelectorAll('[data-diff-attempt]').forEach((btn) => {
            btn.addEventListener('click', () => {
                const idx = parseInt(btn.dataset.diffAttempt, 10);
                const panel = document.getElementById(`attempt-diff-panel-${idx}`);
                if (!panel) return;
                const willOpen = panel.hidden;
                panel.hidden = !willOpen;
                btn.setAttribute('aria-expanded', String(willOpen));
                if (!willOpen || panel.dataset.rendered === 'true') return;

                const curr = attemptArticles[idx];
                const prev = attemptArticles[idx - 1];
                if (!curr || !prev) return;

                const naLabel = t('client_app.event_detail.na', null, 'N/A');
                const currSt = curr.dataset.attemptStatus || naLabel;
                const prevSt = prev.dataset.attemptStatus || naLabel;
                const currLat = parseFloat(curr.dataset.attemptLatency || '0');
                const prevLat = parseFloat(prev.dataset.attemptLatency || '0');
                const deltaLat = currLat - prevLat;
                const deltaSign = deltaLat >= 0 ? '+' : '';

                const prevBodySrc = prev.querySelector('.dh-attempt-body-src');
                const currBodySrc = curr.querySelector('.dh-attempt-body-src');
                const prevBody = prevBodySrc ? JSON.parse(prevBodySrc.textContent || '""') : '';
                const currBody = currBodySrc ? JSON.parse(currBodySrc.textContent || '""') : '';

                const ops = computeLineDiff(prevBody.split('\n'), currBody.split('\n'));
                let bodyHtml = '';
                if (!prevBody && !currBody) {
                    bodyHtml = `<div class="text-slate-400">${escapeHtml(t('client_app.event_detail.diff_both_empty', null, 'Both responses had empty bodies.'))}</div>`;
                } else if (ops === null) {
                    bodyHtml = `<div class="text-amber-300">${escapeHtml(t('client_app.event_detail.diff_cap_exceeded', null, 'Response body exceeds 2,000-line diff cap.'))}</div>`;
                } else {
                    const changed = ops.filter((o) => o.type !== 'eq');
                    if (changed.length === 0) {
                        bodyHtml = `<div class="text-slate-400">${escapeHtml(t('client_app.event_detail.diff_identical', null, 'Response bodies are identical.'))}</div>`;
                    } else {
                        bodyHtml = '<div class="space-y-0.5 max-h-48 overflow-y-auto">' + ops.map((op) => {
                            if (op.type === 'del') return `<div class="dh-diff-del px-2 text-rose-300">- ${escapeHtml(op.text)}</div>`;
                            if (op.type === 'add') return `<div class="dh-diff-add px-2 text-cyan-300">+ ${escapeHtml(op.text)}</div>`;
                            return `<div class="px-2 text-slate-400">  ${escapeHtml(op.text)}</div>`;
                        }).join('') + '</div>';
                    }
                }

                const deltaCls = deltaLat > 0 ? 'text-amber-300' : 'text-cyan-300';
                const paddedIdx = String(idx).padStart(2, '0');
                const diffHeader = t('client_app.event_detail.diff_vs_attempt', { number: paddedIdx }, `[DIFF vs ATTEMPT #${paddedIdx}]`);
                const statusLine = t('client_app.event_detail.diff_status_transition', { prev: prevSt, curr: currSt }, `STATUS: ${prevSt} -> ${currSt}`);
                const deltaFormatted = i18n
                    ? i18n.formatNumber(deltaLat, { minimumFractionDigits: 1, maximumFractionDigits: 1 })
                    : deltaLat.toFixed(1);
                panel.innerHTML = `
                    <div class="flex flex-wrap items-center gap-3 pb-2 border-b border-white/10">
                        <span class="text-cyan-300">${escapeHtml(diffHeader)}</span>
                        <span class="text-slate-300">${escapeHtml(statusLine)}</span>
                        <span class="${deltaCls} tabular-nums">Δ ${escapeHtml(deltaSign + deltaFormatted)}ms</span>
                    </div>
                    ${bodyHtml}
                `;
                panel.dataset.rendered = 'true';
            });
        });
    })();
