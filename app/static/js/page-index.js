// DeadHook page script for index.html
// Extracted verbatim from the inline <script> in this template (Wave 3
// externalization). Jinja {# ... #} comments were stripped; everything
// else is byte-identical. Classic script (no defer/module): ordering vs
// app-core.js is preserved by its position in the template body.
    (function () {
        const t = typeof window.dhT === 'function' ? window.dhT : (_k, _v, f) => f;
        const i18n = window.DeadHookI18n;

        // P1-3: Stripe checkout returns to /dashboard?billing=success|cancel.
        // Show the outcome once and strip the param so filter links built from
        // window.location.search stop carrying it around.
        (function handleBillingReturn() {
            const params = new URLSearchParams(window.location.search);
            const billingState = params.get('billing');
            if (!billingState) return;
            params.delete('billing');
            const cleaned = window.location.pathname + (params.toString() ? `?${params.toString()}` : '') + window.location.hash;
            window.history.replaceState({}, '', cleaned);
            if (billingState === 'success') {
                showToast(t('client_app.index.billing_checkout_success', null, 'Payment received. Activating your Pro plan...'));
            } else {
                showToast(t('client_app.index.billing_checkout_cancel', null, 'Checkout canceled — no charge was made.'), 'error');
            }
        })();

        function buildDashboardFilterUrl(overrides = {}) {
            const params = new URLSearchParams(window.location.search);
            const statusInput = document.querySelector('#filter-form input[name="status"]');
            const epSelect = document.getElementById('filter-endpoint');
            const qInput = document.getElementById('filter-q');

            const statusVal = Object.prototype.hasOwnProperty.call(overrides, 'status')
                ? (overrides.status || '')
                : (statusInput ? statusInput.value : (params.get('status') || ''));
            const epVal = Object.prototype.hasOwnProperty.call(overrides, 'endpoint_id')
                ? (overrides.endpoint_id || '')
                : (epSelect ? epSelect.value : (params.get('endpoint_id') || ''));
            const qVal = Object.prototype.hasOwnProperty.call(overrides, 'q')
                ? String(overrides.q || '').trim()
                : (qInput ? qInput.value : (params.get('q') || '')).trim();

            if (statusVal) params.set('status', statusVal);
            else params.delete('status');

            if (epVal) params.set('endpoint_id', epVal);
            else params.delete('endpoint_id');

            if (qVal) params.set('q', qVal);
            else params.delete('q');

            const qs = params.toString();
            return qs ? `/dashboard?${qs}` : '/dashboard';
        }

        window.refreshDashboard = function () {
            const target = buildDashboardFilterUrl();
            const current = window.location.pathname + window.location.search;
            if (target === current) {
                window.location.reload();
            } else {
                window.location.href = target;
            }
        };

        // Native DLQ dialog wiring
        const dlqDialog = document.getElementById('dlq-batch-dialog');
        const dlqError = document.getElementById('dlq-batch-error');
        if (dlqDialog && window.DeadHookHud) {
            window.DeadHookHud.enableLightDismissFallback(dlqDialog);
        }
        window.openDlqDialog = function () {
            if (dlqError) {
                dlqError.textContent = '';
                dlqError.classList.add('hidden');
            }
            if (dlqDialog && !dlqDialog.open) dlqDialog.showModal();
        };
        document.getElementById('dashboard-refresh-btn')?.addEventListener('click', () => window.refreshDashboard());
        // The filter form's native GET submit serializes empty controls into
        // the URL (e.g. ?endpoint_id=&q=x). Route the submit through the URL
        // builder so empty params are omitted.
        document.getElementById('filter-form')?.addEventListener('submit', (e) => {
            e.preventDefault();
            window.refreshDashboard();
        });
        document.getElementById('batch-replay-btn')?.addEventListener('click', () => window.openDlqDialog());
        document.getElementById('dlq-cancel-btn')?.addEventListener('click', () => dlqDialog?.close());
        let dlqBatchInFlight = false;
        document.getElementById('dlq-batch-form')?.addEventListener('submit', async (e) => {
            e.preventDefault();
            // Serialize double clicks: each submit queues another batch replay.
            if (dlqBatchInFlight) return;
            dlqBatchInFlight = true;
            if (dlqError) {
                dlqError.textContent = '';
                dlqError.classList.add('hidden');
            }
            const epId = document.getElementById('dlq-endpoint-select').value;
            const limit = Number(document.getElementById('dlq-limit').value) || 100;
            const payload = { status: 'dead_letter', limit };
            if (epId) payload.endpoint_id = epId;

            try {
                const res = await fetch('/api/events/batch-replay', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(payload)
                });
                if (res.ok) {
                    const data = await res.json().catch(() => ({}));
                    dlqDialog.close();
                    reloadWithToast(data.message || t('client_app.index.dlq_queued', null, 'DLQ batch replay queued'));
                } else {
                    const errMsg = await readApiError(res, t('client_app.index.dlq_failed', null, 'Batch replay failed'));
                    if (dlqError) {
                        dlqError.textContent = errMsg;
                        dlqError.classList.remove('hidden');
                    } else {
                        dlqDialog.close();
                        showToast(errMsg, 'error');
                    }
                }
            } catch (err) {
                const netMsg = t('client_app.index.dlq_network_error', null, 'Network error executing batch replay');
                if (dlqError) {
                    dlqError.textContent = netMsg;
                    dlqError.classList.remove('hidden');
                } else {
                    showToast(netMsg, 'error');
                }
            } finally {
                dlqBatchInFlight = false;
            }
        });

        // Refresh KPI stats (maps SystemStatsResponse fields with backward-compatible fallbacks)



        let statsRefreshPending = false;
        window.refreshDashboardStats = function () {
            if (statsRefreshPending) return;
            statsRefreshPending = true;
            window.setTimeout(async () => {
                statsRefreshPending = false;
                try {
                    const res = await fetch('/api/stats?summary_only=true');
                    if (!res.ok) return;
                    const s = await res.json();
                    const total = s.total_events ?? s.total ?? 0;
                    const delivered = s.delivered_events ?? s.delivered ?? 0;
                    const retrying = s.retrying_events ?? s.retrying ?? 0;
                    const deadLetter = s.dead_letter_events ?? s.dead_letter ?? 0;
                    const successRate = s.success_rate_percent ?? s.success_rate ?? 100;
                    const fmtNum = (v) => (i18n ? i18n.formatNumber(v) : String(v));
                    const rateStr = i18n ? i18n.formatPercent(successRate) : `${successRate}%`;
                    const set = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
                    set('kpi-total', fmtNum(total));
                    set('kpi-delivered', fmtNum(delivered));
                    set('kpi-retrying', fmtNum(retrying));
                    set('kpi-dead-letter', fmtNum(deadLetter));
                    set('batch-dlq-count', fmtNum(deadLetter));
                    set('kpi-success-rate', t('client_app.index.success_rate', { rate: rateStr }, `${rateStr} success rate`));
                    const batchBtn = document.getElementById('batch-replay-btn');
                    if (batchBtn) batchBtn.hidden = (deadLetter === 0);
                } catch (_) { /* ignore */ }
            }, 1000);
        };

        // P1-6c: render the daily ingest quota once on load. The WS polling
        // keeps using summary_only=true; the quota line is a one-shot fetch.
        (async function renderDailyQuota() {
            try {
                const res = await fetch('/api/stats');
                if (!res.ok) return;
                const s = await res.json();
                if (!s.daily_ingest_limit) return;
                const line = document.getElementById('quota-line');
                if (!line) return;
                const fmtNum = (v) => (i18n ? i18n.formatNumber(v) : String(v));
                line.hidden = false;
                line.textContent = t('client_app.index.quota_line', {
                    used: fmtNum(s.daily_ingest_used),
                    limit: fmtNum(s.daily_ingest_limit),
                }, `Daily quota: ${s.daily_ingest_used} / ${s.daily_ingest_limit} ingests`);
            } catch (_) { /* ignore */ }
        })();

        function statusBadgeSpec(statusVal) {
            const st = String(statusVal || '').toLowerCase();
            if (st === 'delivered') return { cls: 'dh-badge--cyan', label: t('client_app.index.badge_delivered', null, 'DELIVERED') };
            if (st === 'retrying') return { cls: 'dh-badge--amber', label: t('client_app.index.badge_retrying', null, 'RETRYING') };
            if (st === 'dead_letter') return { cls: 'dh-badge--crimson', label: t('client_app.index.badge_dlq_failed', null, 'DLQ FAILED') };
            if (st === 'pending') return { cls: 'dh-badge--violet', label: t('client_app.index.badge_pending', null, 'PENDING') };
            if (st === 'filtered') return { cls: 'dh-badge--muted', label: t('client_app.index.badge_filtered', null, 'FILTERED') };
            if (st === 'manually_resolved') return { cls: 'dh-badge--muted', label: t('client_app.index.badge_manually_resolved', null, 'MANUALLY_RESOLVED') };
            return { cls: 'dh-badge--muted', label: st ? st.toUpperCase() : t('client_app.index.badge_unknown', null, 'UNKNOWN') };
        }

        // Live WebSocket stream

        const dot = document.getElementById('live-dot');
        const statusText = document.getElementById('live-status-text');
        const ageEl = document.getElementById('live-age');
        let lastUpdate = Date.now();

        window.setInterval(() => {
            if (document.hidden) return;
            if (ageEl) {
                if (i18n && typeof i18n.formatRelativeTime === 'function') {
                    ageEl.textContent = i18n.formatRelativeTime(lastUpdate, Date.now());
                } else {
                    const sec = Math.floor((Date.now() - lastUpdate) / 1000);
                    ageEl.textContent = sec < 5 ? t('client_app.dashboard.time_just_now', null, 'just now') : `${sec}s ago`;
                }
            }
        }, 5000);

        let wsRetryAttempt = 0;
        let wsExpiryRetried = false;

        function connectWebSocket() {
            const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
            const ws = new WebSocket(`${protocol}//${window.location.host}/api/ws/events`);
            ws.onopen = () => {
                wsRetryAttempt = 0;
                wsExpiryRetried = false;
                if (dot) dot.setAttribute('data-state', 'live');
                if (statusText) statusText.textContent = t('client_app.index.ws_connected', null, 'Live telemetry connected');
            };
            ws.onmessage = (event) => {
                lastUpdate = Date.now();
                if (ageEl) ageEl.textContent = t('client_app.dashboard.time_just_now', null, 'just now');
                try {
                    const msg = JSON.parse(event.data || '{}');
                    const evt = msg.event || {};
                    const evtId = msg.event_id || evt.id;
                    const nextStatus = msg.status || evt.status;
                    if (msg.type === 'event_ingested' && evtId && !document.getElementById(`event-row-${evtId}`)) {
                        prependIngestedEventRow(msg, evtId, nextStatus || 'pending');
                    } else if (evtId && nextStatus) {
                        scheduleRowUpdate(evtId, nextStatus, msg.attempts_count ?? evt.attempts_count, msg.last_status_code ?? evt.last_status_code);
                    }
                    if (msg.type === 'event_updated' || msg.type === 'event_ingested') {
                        window.refreshDashboardStats();
                    }
                } catch (_) {
                    window.refreshDashboardStats();
                }
            };


            ws.onclose = (event) => {
                if (dot) dot.setAttribute('data-state', 'error');
                if (event && event.code === 1008) {
                    if (!wsExpiryRetried) {
                        // The socket expired on its handshake idle deadline. An
                        // active session has a slid cookie, so one retry reopens
                        // the stream; a still-expired session closes 1008 again.
                        wsExpiryRetried = true;
                        if (statusText) statusText.textContent = t('client_app.index.ws_reconnecting', null, 'Stream disconnected — reconnecting...');
                        window.setTimeout(connectWebSocket, 2000);
                        return;
                    }
                    if (window.DeadHookHud && typeof window.DeadHookHud.showSessionBanner === 'function') {
                        window.DeadHookHud.showSessionBanner();
                    } else {
                        const banner = document.getElementById('session-banner');
                        if (banner) banner.hidden = false;
                    }
                    if (statusText) statusText.textContent = t('client_app.index.ws_expired', null, 'Stream disconnected — session expired');
                    return;
                }
                if (statusText) statusText.textContent = t('client_app.index.ws_reconnecting', null, 'Stream disconnected — reconnecting...');
                const base = Math.min(30000, 2000 * Math.pow(2, wsRetryAttempt));
                wsRetryAttempt += 1;
                const delay = base + Math.floor(Math.random() * 500);
                window.setTimeout(connectWebSocket, delay);
            };
        }
        function prependIngestedEventRow(msg, evtId, statusVal) {
            const params = new URLSearchParams(window.location.search);
            const filterStatus = (params.get('status') || '').toLowerCase();
            const filterEp = params.get('endpoint_id') || '';
            const filterQ = (params.get('q') || '').trim().toLowerCase();
            const ev = msg.event || {};
            const normStatus = String(statusVal || 'pending').toLowerCase();
            if (filterStatus && filterStatus !== normStatus) return;
            if (filterEp && msg.endpoint_id && filterEp !== String(msg.endpoint_id)) return;
            if (filterQ && !String(evtId).toLowerCase().includes(filterQ)) return;

            const tbody = document.getElementById('events-tbody');
            if (!tbody) {
                window.refreshDashboard();
                return;
            }
            const tr = document.createElement('tr');
            tr.id = `event-row-${evtId}`;
            tr.dataset.eventId = evtId;
            tr.dataset.status = normStatus;
            tr.className = 'dh-row-arrival';

            const th = document.createElement('th');
            th.scope = 'row';
            th.className = 'font-mono text-xs text-cyan-300 whitespace-nowrap';
            const link = document.createElement('a');
            link.href = `/events/${encodeURIComponent(evtId)}`;
            link.className = 'dh-touch hover:underline text-left font-mono font-semibold text-cyan-300 min-h-[36px] inline-flex items-center';
            link.textContent = evtId;
            th.appendChild(link);

            const statusTd = document.createElement('td');
            statusTd.id = `status-cell-${evtId}`;
            const spec = statusBadgeSpec(normStatus);
            const badge = document.createElement('span');
            badge.className = `dh-badge ${spec.cls}`;
            badge.textContent = spec.label;
            statusTd.appendChild(badge);

            const provTd = document.createElement('td');
            provTd.className = 'font-mono text-xs text-slate-300 uppercase';
            provTd.textContent = String(msg.provider || ev.provider || 'generic').toUpperCase();

            const epTd = document.createElement('td');
            epTd.className = 'font-mono text-xs text-slate-300';
            epTd.textContent = String(msg.endpoint_name || ev.endpoint_name || msg.endpoint_id || '');

            const attTd = document.createElement('td');
            attTd.id = `attempts-cell-${evtId}`;
            attTd.className = 'font-mono text-xs text-slate-300 tabular-nums';
            attTd.textContent = String(msg.attempts_count ?? ev.attempts_count ?? 0);

            const timeTd = document.createElement('td');
            timeTd.className = 'font-mono text-xs text-slate-400 tabular-nums whitespace-nowrap';
            const timeEl = document.createElement('time');
            const rawTs = msg.created_at || ev.created_at || new Date().toISOString();
            timeEl.dateTime = rawTs;
            timeEl.textContent = String(rawTs).replace('T', ' ').slice(0, 19);
            timeTd.appendChild(timeEl);

            const actTd = document.createElement('td');
            actTd.className = 'text-right';
            const actWrap = document.createElement('div');
            actWrap.className = 'inline-flex flex-wrap items-center justify-end gap-1.5';
            const inspBtn = document.createElement('button');
            inspBtn.type = 'button';
            inspBtn.dataset.action = 'open-event-drawer';
            inspBtn.dataset.eventId = evtId;
            inspBtn.className = 'dh-btn-ghost dh-btn-micro dh-touch';
            inspBtn.textContent = t('client_app.index.inspect_btn', null, 'Inspect');
            const repBtn = document.createElement('button');
            repBtn.type = 'button';
            repBtn.dataset.action = 'replay-event';
            repBtn.dataset.eventId = evtId;
            repBtn.dataset.alreadyDelivered = String(normStatus === 'delivered');
            repBtn.className = 'dh-btn-amber dh-btn-micro dh-touch';
            repBtn.textContent = t('client_app.index.replay_btn', null, 'Replay');
            actWrap.append(inspBtn, repBtn);
            actTd.appendChild(actWrap);

            tr.append(th, statusTd, provTd, epTd, attTd, timeTd, actTd);
            tbody.prepend(tr);
            while (tbody.children.length > 30) {
                tbody.lastElementChild.remove();
            }
        }

        // FE-01: batch WS row updates into one animation frame. Each burst
        // costs two rAF ticks (remove class, re-apply) instead of one forced
        // reflow (`offsetWidth`) per message.
        const pendingRowUpdates = new Map();
        let rowFlushScheduled = false;
        function scheduleRowUpdate(evtId, nextStatus, attemptsCount, lastStatusCode) {
            pendingRowUpdates.set(evtId, { nextStatus, attemptsCount, lastStatusCode });
            if (rowFlushScheduled) return;
            rowFlushScheduled = true;
            requestAnimationFrame(() => {
                rowFlushScheduled = false;
                const updates = Array.from(pendingRowUpdates.entries());
                pendingRowUpdates.clear();
                for (const [id] of updates) {
                    const row = document.getElementById(`event-row-${id}`);
                    if (row) row.classList.remove('dh-row-arrival');
                }
                requestAnimationFrame(() => {
                    for (const [id, payload] of updates) {
                        const statusVal = payload.nextStatus;
                        const row = document.getElementById(`event-row-${id}`);
                        if (!row) continue;
                        row.dataset.status = String(statusVal).toLowerCase();
                        row.classList.add('dh-row-arrival');
                        const statusCell = document.getElementById(`status-cell-${id}`);
                        if (statusCell) {
                            const spec = statusBadgeSpec(statusVal);
                            statusCell.innerHTML = `<span class="dh-badge ${spec.cls}">${escapeHtml(spec.label)}</span>`;
                        }
                        if (payload.attemptsCount !== undefined && payload.attemptsCount !== null) {
                            const attCell = document.getElementById(`attempts-cell-${id}`);
                            if (attCell) {
                                const codePart = payload.lastStatusCode ? ` (${payload.lastStatusCode})` : '';
                                attCell.textContent = `${payload.attemptsCount}${codePart}`;
                            }
                        }
                        // Keep the replay button's delivered flag in sync so a
                        // WS transition to delivered still shows the confirm
                        // modal instead of silently hitting a 409.
                        const replayBtn = row.querySelector('[data-action="replay-event"]');
                        if (replayBtn) {
                            replayBtn.setAttribute('data-already-delivered', String(String(statusVal).toLowerCase() === 'delivered'));
                        }
                    }
                });
            });
        }
        connectWebSocket();
    })();
