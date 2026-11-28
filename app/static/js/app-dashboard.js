// Behavior for signed-in pages only. base.html loads this file when user is set.
// Function declarations stay at the top level. Inline handlers can then call them.
// The file loads after app-core.js and uses its helpers for toasts, errors, and dialogs.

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
        statusCell.innerHTML = '<span class="dh-badge dh-badge--amber">[RETRYING]</span>';
        const badgeEl = statusCell.querySelector('.dh-badge');
        if (badgeEl && window.DeadHookHud && typeof window.DeadHookHud.scramble === 'function') {
            window.DeadHookHud.scramble(badgeEl, '[RETRYING]', 220);
        }
    }
}

async function replayEvent(eventId, alreadyDelivered = false, skipConfirm = false) {
    // Require confirmation for delivered events or mobile touch taps to prevent accidental replay.
    // A delivered event needs the force flag on the replay URL.
    const isCoarseOrMobile = typeof window.matchMedia === 'function'
        && window.matchMedia('(pointer: coarse), (max-width: 767px)').matches;
    if (!skipConfirm && (alreadyDelivered || isCoarseOrMobile)) {
        const confirmed = window.DeadHookHud && typeof window.DeadHookHud.confirmModal === 'function'
            ? await window.DeadHookHud.confirmModal({
                title: alreadyDelivered ? 'REPLAY DELIVERED EVENT' : 'CONFIRM EVENT REPLAY',
                message: alreadyDelivered
                    ? 'This webhook was already delivered. A replay can create a duplicate order downstream. Replay anyway?'
                    : `Queue webhook event ${eventId} for immediate downstream replay?`,
                confirmLabel: alreadyDelivered ? 'REPLAY ANYWAY' : 'QUEUE REPLAY',
                cancelLabel: 'ABORT',
                tone: 'amber',
            })
            : false;
        if (!confirmed) return false;
    }
    try {
        const url = alreadyDelivered ? `/api/events/${eventId}/replay?force=true` : `/api/events/${eventId}/replay`;
        const res = await fetch(url, { method: 'POST' });
        if (res.ok) {
            // A page without the table cannot show the row feedback. The code reloads and shows the toast then.
            if (document.getElementById('events-tbody')) {
                triggerRowReplayFeedback(eventId);
                // The drawer flow sets skipConfirm and suppresses the duplicate toast.
                if (!skipConfirm) {
                    showToast(`Replay queued for ${eventId}`);
                }
                if (typeof window.refreshDashboardStats === 'function') {
                    window.refreshDashboardStats();
                }
            } else {
                reloadWithToast(`Replay queued for ${eventId}`);
            }
            return true;
        } else {
            showToast(await readApiError(res, "Replay failed"), "error");
            return false;
        }
    } catch (err) {
        showToast("Network error triggering replay", "error");
        return false;
    }
}

async function handleLogout() {
    try {
        const res = await fetch('/auth/logout', {
            method: 'POST',
            headers: {
                'X-Requested-With': 'XMLHttpRequest'
            }
        });
        if (res.ok) {
            // The replace call drops the signed-in page from the session history.
            window.location.replace('/');
            return;
        }
    } catch (err) { /* Fall back to the home page. */ }
    window.location.replace('/');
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
        openPortal();
    } else if (action === 'start-checkout') {
        startCheckout();
    } else if (action === 'replay-event') {
        const eventId = actionEl.getAttribute('data-event-id');
        if (eventId) {
            replayEvent(eventId, actionEl.getAttribute('data-already-delivered') === 'true');
        }
    } else if (action === 'open-event-drawer') {
        const eventId = actionEl.getAttribute('data-event-id');
        if (eventId && window.DeadHookHud && typeof window.DeadHookHud.openEventDrawer === 'function') {
            window.DeadHookHud.openEventDrawer(eventId);
        }
    }
});

async function startCheckout() {
    try {
        showToast("Opening Stripe checkout...");
        const res = await fetch('/api/billing/checkout', { method: 'POST' });
        if (res.ok) {
            const data = await res.json();
            if (data.checkout_url) {
                window.location.href = data.checkout_url;
            }
        } else {
            showToast(await readApiError(res, "Checkout error"), "error");
        }
    } catch (err) {
        showToast("Network error starting checkout", "error");
    }
}

async function openPortal() {
    try {
        showToast("Opening billing portal...");
        const res = await fetch('/api/billing/portal', { method: 'POST' });
        if (res.ok) {
            const data = await res.json();
            if (data.portal_url) {
                window.location.href = data.portal_url;
            }
        } else {
            showToast(await readApiError(res, "Billing portal error"), "error");
        }
    } catch (err) {
        showToast("Network error opening billing portal", "error");
    }
}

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
    if (diffSec < 5) return 'just now';
    if (diffSec < 60) return `${diffSec}s ago`;
    const mins = Math.floor(diffSec / 60);
    if (mins < 60) return `${mins}m ago`;
    const hours = Math.floor(mins / 60);
    if (hours < 24) return `${hours}h ago`;
    const days = Math.floor(hours / 24);
    return `${days}d ago`;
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
            el.textContent = '(due now)';
        } else if (remSec < 60) {
            el.textContent = `(in ${remSec}s)`;
        } else {
            const mins = Math.floor(remSec / 60);
            const secs = remSec % 60;
            el.textContent = `(in ${mins}m ${secs}s)`;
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
