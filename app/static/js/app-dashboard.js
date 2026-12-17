// Behavior for signed-in pages only. base.html loads this file when user is set.
// Function declarations stay at the top level. Inline handlers can then call them.
// The file loads after app-core.js and uses its helpers for toasts, errors, and dialogs.

function _dashT(key, vars, fallback) {
    if (typeof window.dhT === 'function') {
        return window.dhT(key, vars, fallback);
    }
    if (typeof fallback !== 'string') return String(key || '');
    if (!vars || typeof vars !== 'object') return fallback;
    return fallback.replace(/\{([a-zA-Z0-9_]+)\}/g, (m, k) => (
        Object.prototype.hasOwnProperty.call(vars, k) && vars[k] !== undefined && vars[k] !== null
            ? String(vars[k])
            : m
    ));
}

function _dashHomeUrl() {
    if (window.DeadHookI18n && typeof window.DeadHookI18n.getLocaleHomeUrl === 'function') {
        return window.DeadHookI18n.getLocaleHomeUrl();
    }
    return '/';
}

function triggerRowReplayFeedback(eventId) {
    const row = document.getElementById(`event-row-${eventId}`);
    if (row) {
        row.dataset.status = 'retrying';
        row.classList.remove('dh-row-arrival');
        // The class removal and the forced reflow restart the row animation on repeat replays.
        void row.offsetWidth;
        row.classList.add('dh-row-arrival');
        window.setTimeout(() => {
            row.classList.remove('dh-row-arrival');
        }, 920);
    }

    const statusCell = document.getElementById(`status-cell-${eventId}`);
    if (statusCell) {
        const retryingLabel = _dashT('client_app.dashboard.badge_retrying_bracket', null, '[RETRYING]');
        const badgeEl = document.createElement('span');
        badgeEl.className = 'dh-badge dh-badge--amber';
        badgeEl.textContent = retryingLabel;
        statusCell.textContent = '';
        statusCell.appendChild(badgeEl);
        if (window.DeadHookHud && typeof window.DeadHookHud.scramble === 'function') {
            window.DeadHookHud.scramble(badgeEl, retryingLabel, 220);
        }
    }
}

// One replay POST per event id: a rapid double click must not queue two
// manual replays for the same event.
const _replayInFlight = new Set();

async function replayEvent(eventId, alreadyDelivered = false, skipConfirm = false, triggerBtn = null) {
    if (_replayInFlight.has(eventId)) return false;
    // Require confirmation for delivered events or mobile touch taps to prevent accidental replay.
    // A delivered event needs the force flag on the replay URL.
    const isCoarseOrMobile = typeof window.matchMedia === 'function'
        && window.matchMedia('(pointer: coarse), (max-width: 767px)').matches;
    if (!skipConfirm && (alreadyDelivered || isCoarseOrMobile)) {
        const confirmed = window.DeadHookHud && typeof window.DeadHookHud.confirmModal === 'function'
            ? await window.DeadHookHud.confirmModal({
                title: alreadyDelivered
                    ? _dashT('client_app.dashboard.confirm_replay_delivered_title', null, 'REPLAY DELIVERED EVENT')
                    : _dashT('client_app.dashboard.confirm_replay_title', null, 'CONFIRM EVENT REPLAY'),
                message: alreadyDelivered
                    ? _dashT('client_app.dashboard.confirm_replay_delivered_msg', null, 'This webhook was already delivered. A replay can create a duplicate order downstream. Replay anyway?')
                    : _dashT('client_app.dashboard.confirm_replay_msg', { event_id: eventId }, `Queue webhook event ${eventId} for immediate downstream replay?`),
                confirmLabel: alreadyDelivered
                    ? _dashT('client_app.dashboard.confirm_replay_delivered_btn', null, 'REPLAY ANYWAY')
                    : _dashT('client_app.dashboard.confirm_replay_btn', null, 'QUEUE REPLAY'),
                cancelLabel: _dashT('client_app.dashboard.confirm_abort', null, 'ABORT'),
                tone: 'amber',
            })
            : false;
        if (!confirmed) return false;
    }
    _replayInFlight.add(eventId);
    if (triggerBtn) {
        triggerBtn.dataset.loading = 'true';
        triggerBtn.disabled = true;
    }
    try {
        const url = alreadyDelivered ? `/api/events/${eventId}/replay?force=true` : `/api/events/${eventId}/replay`;
        const res = await fetch(url, { method: 'POST' });
        if (res.ok) {
            const queuedMsg = _dashT('client_app.dashboard.replay_queued', { event_id: eventId }, `Replay queued for ${eventId}`);
            // A page without the table cannot show the row feedback. The code reloads and shows the toast then.
            if (document.getElementById('events-tbody')) {
                triggerRowReplayFeedback(eventId);
                // The drawer flow sets skipConfirm and suppresses the duplicate toast.
                if (!skipConfirm) {
                    showToast(queuedMsg);
                }
                if (typeof window.refreshDashboardStats === 'function') {
                    window.refreshDashboardStats();
                }
            } else {
                reloadWithToast(queuedMsg);
            }
            return true;
        } else {
            showToast(await readApiError(res, _dashT('client_app.dashboard.replay_failed', null, 'Replay failed')), 'error');
            return false;
        }
    } catch (err) {
        showToast(_dashT('client_app.dashboard.replay_network_error', null, 'Network error triggering replay'), 'error');
        return false;
    } finally {
        _replayInFlight.delete(eventId);
        if (triggerBtn) {
            delete triggerBtn.dataset.loading;
            triggerBtn.disabled = false;
        }
    }
}

async function handleLogout() {
    const homeUrl = _dashHomeUrl();
    try {
        const res = await fetch('/auth/logout', {
            method: 'POST',
            headers: {
                'X-Requested-With': 'XMLHttpRequest'
            }
        });
        if (res.ok) {
            // The replace call drops the signed-in page from the session history.
            window.location.replace(homeUrl);
            return;
        }
    } catch (err) { /* Fall back to the home page. */ }
    window.location.replace(homeUrl);
}

// A restored back-forward cache page can show stale session state. A reload refreshes the data.
window.addEventListener('pageshow', (event) => {
    if (event.persisted) {
        window.location.reload();
    }
});

// One delegated listener replaces inline on* attributes. The strict CSP forbids those attributes.
// The listener reads the target on each click, so rebuilt rows keep their behavior.
document.addEventListener('click', (event) => {
    const actionEl = event.target instanceof Element ? event.target.closest('[data-action]') : null;
    if (!actionEl) return;
    const action = actionEl.getAttribute('data-action');
    if (action === 'open-portal') {
        openPortal(actionEl);
    } else if (action === 'start-checkout') {
        startCheckout(actionEl);
    } else if (action === 'replay-event') {
        const eventId = actionEl.getAttribute('data-event-id');
        if (eventId) {
            replayEvent(eventId, actionEl.getAttribute('data-already-delivered') === 'true', false, actionEl);
        }
    } else if (action === 'open-event-drawer') {
        const eventId = actionEl.getAttribute('data-event-id');
        if (eventId && window.DeadHookHud && typeof window.DeadHookHud.openEventDrawer === 'function') {
            window.DeadHookHud.openEventDrawer(eventId);
        }
    }
});

let checkoutInFlight = false;
async function startCheckout(triggerBtn = null) {
    if (checkoutInFlight) return;
    checkoutInFlight = true;
    if (triggerBtn) triggerBtn.disabled = true;
    try {
        showToast(_dashT('client_app.dashboard.checkout_opening', null, 'Opening Stripe checkout...'));
        const res = await fetch('/api/billing/checkout', { method: 'POST' });
        if (res.ok) {
            const data = await res.json();
            if (data.checkout_url) {
                window.location.href = data.checkout_url;
                return;
            }
        } else {
            showToast(await readApiError(res, _dashT('client_app.dashboard.checkout_error', null, 'Checkout error')), 'error');
        }
    } catch (err) {
        showToast(_dashT('client_app.dashboard.checkout_network_error', null, 'Network error starting checkout'), 'error');
    } finally {
        checkoutInFlight = false;
        if (triggerBtn) triggerBtn.disabled = false;
    }
}

let portalInFlight = false;
async function openPortal(triggerBtn = null) {
    if (portalInFlight) return;
    portalInFlight = true;
    if (triggerBtn) triggerBtn.disabled = true;
    try {
        showToast(_dashT('client_app.dashboard.portal_opening', null, 'Opening billing portal...'));
        const res = await fetch('/api/billing/portal', { method: 'POST' });
        if (res.ok) {
            const data = await res.json();
            if (data.portal_url) {
                window.location.href = data.portal_url;
                return;
            }
        } else {
            showToast(await readApiError(res, _dashT('client_app.dashboard.portal_error', null, 'Billing portal error')), 'error');
        }
    } catch (err) {
        showToast(_dashT('client_app.dashboard.portal_network_error', null, 'Network error opening billing portal'), 'error');
    } finally {
        portalInFlight = false;
        if (triggerBtn) triggerBtn.disabled = false;
    }
}

function showProUpgradeBanner() {
    if (document.getElementById('pro-upgrade-banner')) return;
    // Do not prompt already-Pro accounts (whose sidebar renders open-portal without start-checkout).
    const hasPortalOnly = Boolean(
        document.querySelector('[data-action="open-portal"]')
        && !document.querySelector('[data-action="start-checkout"]')
    );
    if (hasPortalOnly) return;

    const host = document.getElementById('main') || document.body;
    if (!host) return;

    const banner = document.createElement('div');
    banner.id = 'pro-upgrade-banner';
    banner.setAttribute('role', 'region');
    banner.setAttribute(
        'aria-label',
        _dashT('client_app.dashboard.pro_banner_aria', null, 'Pro plan upgrade confirmation')
    );
    banner.className = 'mb-4 dh-card p-4 border-cyan-400/30 bg-cyan-500/10 flex flex-col md:flex-row md:items-center justify-between gap-3 text-xs font-mono text-cyan-300';

    const message = document.createElement('span');
    message.textContent = _dashT(
        'client_app.dashboard.pro_banner_msg',
        null,
        'Ready to upgrade to DeadHook Pro? Click below to continue to Stripe checkout.'
    );

    const actions = document.createElement('div');
    actions.className = 'flex flex-wrap items-center gap-2 shrink-0';

    const confirmBtn = document.createElement('button');
    confirmBtn.type = 'button';
    confirmBtn.id = 'pro-upgrade-confirm-btn';
    confirmBtn.setAttribute('data-action', 'start-checkout');
    confirmBtn.className = 'dh-btn-primary dh-btn-micro dh-touch';
    confirmBtn.textContent = _dashT(
        'client_app.dashboard.pro_banner_cta',
        null,
        'Continue to Checkout'
    );

    const dismissBtn = document.createElement('button');
    dismissBtn.type = 'button';
    dismissBtn.id = 'pro-upgrade-dismiss-btn';
    dismissBtn.className = 'dh-btn-ghost dh-btn-micro dh-touch';
    dismissBtn.textContent = _dashT(
        'client_app.dashboard.pro_banner_dismiss',
        null,
        'Dismiss'
    );
    dismissBtn.addEventListener('click', () => {
        banner.remove();
    });

    actions.appendChild(confirmBtn);
    actions.appendChild(dismissBtn);
    banner.appendChild(message);
    banner.appendChild(actions);
    host.prepend(banner);
}

document.addEventListener('DOMContentLoaded', () => {
    const params = new URLSearchParams(window.location.search);
    if (params.get('plan') === 'pro') {
        params.delete('plan');
        const nextUrl = window.location.pathname + (params.toString() ? `?${params.toString()}` : '') + window.location.hash;
        window.history.replaceState(null, '', nextUrl);
        showProUpgradeBanner();
    }
});

// Timestamps come from the server in UTC. Treat a missing zone as UTC.
function parseUtcTimestamp(isoStr) {
    if (!isoStr) return NaN;
    const trimmed = String(isoStr).trim().replace(' ', 'T');
    const normalized = (trimmed.endsWith('Z') || /[+-]\d{2}:\d{2}$/.test(trimmed))
        ? trimmed
        : `${trimmed}Z`;
    return Date.parse(normalized);
}

function formatRelativeTime(diffSec) {
    if (diffSec < 5) return _dashT('client_app.dashboard.time_just_now', null, 'just now');
    if (window.DeadHookI18n && typeof window.DeadHookI18n.formatRelativeTime === 'function') {
        return window.DeadHookI18n.formatRelativeTime(Date.now() - (diffSec * 1000), Date.now());
    }
    if (diffSec < 60) return _dashT('client_app.dashboard.time_sec_ago', { count: diffSec }, `${diffSec}s ago`);
    const mins = Math.floor(diffSec / 60);
    if (mins < 60) return _dashT('client_app.dashboard.time_min_ago', { count: mins }, `${mins}m ago`);
    const hours = Math.floor(mins / 60);
    if (hours < 24) return _dashT('client_app.dashboard.time_hour_ago', { count: hours }, `${hours}h ago`);
    const days = Math.floor(hours / 24);
    return _dashT('client_app.dashboard.time_day_ago', { count: days }, `${days}d ago`);
}

function updateTimeElements() {
    const now = Date.now();
    document.querySelectorAll('time[data-relative]').forEach((el) => {
        const ts = parseUtcTimestamp(el.getAttribute('datetime'));
        if (Number.isNaN(ts)) return;
        // A small clock skew between the server and the client must not produce a negative age.
        const diffSec = Math.max(0, Math.round((now - ts) / 1000));
        el.textContent = formatRelativeTime(diffSec);
    });
    document.querySelectorAll('time[data-countdown]').forEach((el) => {
        const ts = parseUtcTimestamp(el.getAttribute('datetime'));
        if (Number.isNaN(ts)) return;
        const remSec = Math.round((ts - now) / 1000);
        if (remSec <= 0) {
            el.textContent = _dashT('client_app.dashboard.countdown_due_now', null, '(due now)');
        } else if (remSec < 60) {
            el.textContent = _dashT('client_app.dashboard.countdown_sec', { sec: remSec }, `(in ${remSec}s)`);
        } else {
            const mins = Math.floor(remSec / 60);
            const secs = remSec % 60;
            el.textContent = _dashT('client_app.dashboard.countdown_min_sec', { min: mins, sec: secs }, `(in ${mins}m ${secs}s)`);
        }
    });
}

// Page scripts call this after they rebuild a table with fresh datetime values.
window.refreshRelativeTimes = updateTimeElements;

document.addEventListener('DOMContentLoaded', () => {
    // The timer runs only when the page shows a time element.
    if (!document.querySelector('time[data-relative], time[data-countdown]')) return;
    updateTimeElements();
    setInterval(() => {
        // Do not tick in a hidden tab.
        if (document.hidden) return;
        updateTimeElements();
    }, 1000);
});

// A returning tab refreshes the times at once, because the interval skipped its hidden ticks.
document.addEventListener('visibilitychange', () => {
    if (!document.hidden) updateTimeElements();
});
