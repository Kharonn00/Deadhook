// Ensure all AJAX fetch requests carry X-Requested-With for CSRF protection
        (function() {
            const originalFetch = window.fetch;
            window.fetch = async function(url, options = {}) {
                options = options || {};
                options.headers = options.headers || {};
                if (options.headers instanceof Headers) {
                    if (!options.headers.has('X-Requested-With')) {
                        options.headers.set('X-Requested-With', 'XMLHttpRequest');
                    }
                } else if (Array.isArray(options.headers)) {
                    options.headers.push(['X-Requested-With', 'XMLHttpRequest']);
                } else {
                    options.headers['X-Requested-With'] = 'XMLHttpRequest';
                }
                const res = await originalFetch(url, options);
                const path = window.location.pathname;
                const isAuthPage = path === '/login' || path === '/register' || path.startsWith('/auth/');
                if (!isAuthPage && (res.status === 401 || (res.redirected && res.url && res.url.includes('/login')))) {
                    const banner = document.getElementById('session-banner');
                    if (banner) banner.hidden = false;
                }
                return res;
            };
        })();

        // Restore flash toast saved before a page reload.
        document.addEventListener('DOMContentLoaded', () => {
            try {
                const raw = sessionStorage.getItem('dh_flash');
                if (raw) {
                    sessionStorage.removeItem('dh_flash');
                    const parsed = JSON.parse(raw);
                    if (parsed && parsed.message) {
                        showToast(parsed.message, parsed.type || 'success');
                    }
                }
            } catch (e) { /* Ignore storage errors */ }
        });

        // Menu button for small screens.
        (function () {
            const btn = document.getElementById('nav-toggle');
            const menu = document.getElementById('nav-menu');
            if (!btn || !menu) return;
            function isOpen() {
                return btn.getAttribute('aria-expanded') === 'true';
            }
            function setOpen(open, returnFocus = false) {
                btn.setAttribute('aria-expanded', String(open));
                menu.classList.toggle('hidden', !open);
                menu.classList.toggle('flex', open);
                if (returnFocus) btn.focus();
            }
            btn.addEventListener('click', () => {
                setOpen(!isOpen());
            });
            menu.addEventListener('click', (e) => {
                if (e.target.closest('a')) setOpen(false);
            });
            document.addEventListener('click', (e) => {
                if (isOpen() && !menu.contains(e.target) && !btn.contains(e.target)) {
                    setOpen(false);
                }
            });
            document.addEventListener('keydown', (e) => {
                if (e.key === 'Escape' && isOpen()) {
                    setOpen(false, true);
                }
            });
            window.matchMedia('(min-width: 1024px)').addEventListener('change', (e) => {
                if (e.matches) setOpen(false);
            });
        })();

        function showToast(message, type = 'success') {
            const toast = document.getElementById('toast');
            if (!toast) return;
            if (window._toastTimer) {
                clearTimeout(window._toastTimer);
            }
            toast.textContent = message;
            if (type === 'success') {
                toast.className = "fixed bottom-5 right-5 z-50 transform transition-all duration-300 translate-y-0 opacity-100 bg-emerald-700 text-white px-4 py-3 rounded-lg shadow-xl text-sm font-medium flex items-center gap-2";
            } else {
                toast.className = "fixed bottom-5 right-5 z-50 transform transition-all duration-300 translate-y-0 opacity-100 bg-rose-700 text-white px-4 py-3 rounded-lg shadow-xl text-sm font-medium flex items-center gap-2";
            }
            const duration = type === 'error' ? 6000 : 3500;
            window._toastTimer = setTimeout(() => {
                toast.classList.add('translate-y-20', 'opacity-0');
            }, duration);
        }

        function reloadWithToast(message, type = 'success') {
            try {
                sessionStorage.setItem('dh_flash', JSON.stringify({ message, type }));
            } catch (e) { /* Ignore storage errors */ }
            window.location.reload();
        }

        async function copyToClipboard(text) {
            try {
                await navigator.clipboard.writeText(text);
                showToast("Copied to clipboard!");
            } catch (err) {
                showToast("Failed to copy", "error");
            }
        }

        async function replayEvent(eventId, alreadyDelivered = false) {
            // A delivered event can create a duplicate order. Ask first.
            if (alreadyDelivered && !confirm("This webhook was already delivered. A replay can create a duplicate order downstream. Replay anyway?")) return;
            try {
                const url = alreadyDelivered ? `/api/events/${eventId}/replay?force=true` : `/api/events/${eventId}/replay`;
                const res = await fetch(url, { method: 'POST' });
                if (res.ok) {
                    if (document.getElementById('events-tbody')) {
                        showToast(`Replay queued for ${eventId}`);
                        if (typeof window.refreshDashboardStats === 'function') {
                            window.refreshDashboardStats();
                        }
                    } else {
                        reloadWithToast(`Replay queued for ${eventId}`);
                    }
                } else {
                    const data = await res.json();
                    showToast(data.detail || "Replay failed", "error");
                }
            } catch (err) {
                showToast("Network error triggering replay", "error");
            }
        }

        async function batchReplayDLQ() {
            if (typeof window.openDlqDialog === 'function') {
                window.openDlqDialog();
                return;
            }
            if (!confirm("Are you sure you want to replay all Dead-Letter webhooks?")) return;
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
            } catch (err) { /* Fallback to home page */ }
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

        function escapeHtml(str) {
            if (str === null || str === undefined) return '';
            return String(str)
                .replace(/&/g, '&amp;')
                .replace(/</g, '&lt;')
                .replace(/>/g, '&gt;')
                .replace(/"/g, '&quot;')
                .replace(/'/g, '&#39;');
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
            // Public pages have no time elements. Do not start a timer there.
            if (!document.querySelector('time[data-relative], time[data-countdown]')) return;
            updateTimeElements();
            setInterval(updateTimeElements, 1000);
        });
