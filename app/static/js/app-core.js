// Shared behavior for every page. Load this file at the end of the body.
// Function declarations stay at the top level. Inline handlers can then call them.

// Add X-Requested-With to every AJAX request. The server uses it for CSRF checks.
(function () {
    const originalFetch = window.fetch;
    window.fetch = async function (url, options = {}) {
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

// Restore a toast that a page saved before a reload.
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
    } catch (e) { /* Ignore storage errors. */ }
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

// Dismiss a help tooltip with Escape (WCAG 1.4.13).
// The attribute clears when the pointer or the focus leaves the help button.
(function () {
    const SEL = '.dh-help-btn';
    function buttonFor(node) {
        if (!node || !node.closest) return null;
        return node.closest(SEL);
    }
    function clear(btn, next) {
        if (btn && (!next || !btn.contains(next))) btn.removeAttribute('data-dismissed');
    }
    document.addEventListener('keydown', (e) => {
        if (e.key !== 'Escape') return;
        const btn = buttonFor(document.activeElement);
        if (btn) btn.setAttribute('data-dismissed', '');
    });
    document.addEventListener('focusout', (e) => {
        clear(buttonFor(e.target), e.relatedTarget);
    });
    document.addEventListener('mouseout', (e) => {
        clear(buttonFor(e.target), e.relatedTarget);
    });
    // A new focus or a new hover always resets the dismissal.
    // This keeps the tooltip available after the visitor moves away and back.
    document.addEventListener('focusin', (e) => {
        const btn = buttonFor(e.target);
        if (btn) btn.removeAttribute('data-dismissed');
    });
    document.addEventListener('pointerover', (e) => {
        const btn = buttonFor(e.target);
        if (btn) btn.removeAttribute('data-dismissed');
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
    } catch (e) { /* Ignore storage errors. */ }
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

function escapeHtml(str) {
    if (str === null || str === undefined) return '';
    return String(str)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}
