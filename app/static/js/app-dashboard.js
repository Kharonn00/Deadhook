// Behavior for signed-in pages only. base.html loads this file when user is set.
// Function declarations stay at the top level. Inline handlers can then call them.

function triggerRowReplayFeedback(eventId) {
    const row = document.getElementById(`event-row-${eventId}`);
    if (row) {
        row.dataset.status = 'retrying';
        row.classList.remove('dh-row-arrival');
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
            if (document.getElementById('events-tbody')) {
                triggerRowReplayFeedback(eventId);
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
            const data = await res.json();
            showToast(data.detail || "Replay failed", "error");
            return false;
        }
    } catch (err) {
        showToast("Network error triggering replay", "error");
        return false;
    }
}

async function batchReplayDLQ() {
    if (typeof window.openDlqDialog === 'function') {
        window.openDlqDialog();
        return;
    }
    const confirmed = window.DeadHookHud && typeof window.DeadHookHud.confirmModal === 'function'
        ? await window.DeadHookHud.confirmModal({
            title: 'RELEASE DEAD-LETTER QUEUE',
            message: 'Are you sure you want to replay all Dead-Letter webhooks?',
            confirmLabel: 'RELEASE DLQ',
            cancelLabel: 'ABORT',
            tone: 'amber',
        })
        : false;
    if (!confirmed) return;
    try {
        const res = await fetch('/api/events/batch-replay', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ status: 'dead_letter' })
        });
        const data = await res.json();
        if (res.ok) {
            reloadWithToast(data.message);
        } else {
            showToast(data.detail || "Batch replay failed", "error");
        }
    } catch (err) {
        showToast("Error executing batch replay", "error");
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
            window.location.href = '/';
            return;
        }
    } catch (err) { /* Fall back to the home page. */ }
    window.location.href = '/';
}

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
            const err = await res.json();
            showToast(err.detail || "Checkout error", "error");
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
            const err = await res.json();
            showToast(err.detail || "Billing portal error", "error");
        }
    } catch (err) {
        showToast("Network error opening billing portal", "error");
    }
}

async function simulatePlanToggle() {
    try {
        const res = await fetch('/api/billing/simulate-upgrade', { method: 'POST' });
        if (res.ok) {
            const data = await res.json();
            reloadWithToast(data.message);
        }
    } catch (err) {
        showToast("Error toggling plan", "error");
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

document.addEventListener('visibilitychange', () => {
    if (!document.hidden) updateTimeElements();
});
