// DeadHook page script for login.html
// Extracted verbatim from the inline <script> in this template (Wave 3
// externalization). Jinja {# ... #} comments were stripped; everything
// else is byte-identical. Classic script (no defer/module): ordering vs
// app-core.js is preserved by its position in the template body.
    (function () {
        const form = document.getElementById('login-form');
        const emailInput = document.getElementById('email');
        const passwordInput = document.getElementById('password');
        const alertBox = document.getElementById('error-alert');
        const submitBtn = document.getElementById('submit-btn');
        const submitTextEl = document.getElementById('submit-text');
        const DEFAULT_LABEL = 'Sign In';

        function setControlsDisabled(disabled) {
            emailInput.disabled = disabled;
            passwordInput.disabled = disabled;
            submitBtn.disabled = disabled;
        }

        form.addEventListener('submit', async (e) => {
            e.preventDefault();
            const email = emailInput.value.trim();
            const password = passwordInput.value;

            alertBox.classList.add('hidden');
            setControlsDisabled(true);
            submitTextEl.textContent = 'Verifying...';

            try {
                const res = await fetch('/auth/login', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ email, password })
                });
                if (res.ok) {
                    const data = await res.json().catch(() => ({}));
                    submitTextEl.textContent = 'Authenticated';


                    const rawNext = new URLSearchParams(window.location.search).get('next');
                    const safeNext = window.DeadHookHud?.sanitizeNextPath
                        ? window.DeadHookHud.sanitizeNextPath(rawNext, '/dashboard')
                        : '/dashboard';
                    const target2fa = safeNext !== '/dashboard' ? `/auth/2fa?next=${encodeURIComponent(safeNext)}` : '/auth/2fa';
                    window.location.href = data.requires_2fa ? target2fa : safeNext;
                    return;
                }
                alertBox.textContent = await readApiError(res, 'Invalid email or password.');
                alertBox.classList.remove('hidden');
                window.DeadHookHud?.triggerShake('auth-frame');
            } catch (err) {
                alertBox.textContent = 'Network error. Please try again.';
                alertBox.classList.remove('hidden');
                window.DeadHookHud?.triggerShake('auth-frame');
            }

            setControlsDisabled(false);
            if (window.DeadHookHud?.scramble) {
                window.DeadHookHud.scramble(submitTextEl, DEFAULT_LABEL, 180);
            } else {
                submitTextEl.textContent = DEFAULT_LABEL;
            }
        });
    })();
