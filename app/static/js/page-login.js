// DeadHook page script for login.html
// Extracted verbatim from the inline <script> in this template (Wave 3
// externalization). Jinja {# ... #} comments were stripped; everything
// else is byte-identical. Classic script (no defer/module): ordering vs
// app-core.js is preserved by its position in the template body.
    (function () {
        const t = typeof window.dhT === 'function' ? window.dhT : (_k, _v, f) => f;
        const form = document.getElementById('login-form');
        const emailInput = document.getElementById('email');
        const passwordInput = document.getElementById('password');
        const rememberInput = document.getElementById('remember-me');
        const alertBox = document.getElementById('error-alert');
        const submitBtn = document.getElementById('submit-btn');
        const submitTextEl = document.getElementById('submit-text');
        const DEFAULT_LABEL = t('client_public.login.submit_default', null, 'Sign In');

        function setControlsDisabled(disabled) {
            emailInput.disabled = disabled;
            passwordInput.disabled = disabled;
            if (rememberInput) rememberInput.disabled = disabled;
            submitBtn.disabled = disabled;
        }

        form.addEventListener('submit', async (e) => {
            e.preventDefault();
            const email = emailInput.value.trim();
            const password = passwordInput.value;
            const remember_me = Boolean(rememberInput && rememberInput.checked);

            alertBox.classList.add('hidden');
            setControlsDisabled(true);
            submitTextEl.textContent = t('client_public.auth.verifying', null, 'Verifying...');

            try {
                const res = await fetch('/auth/login', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ email, password, remember_me })
                });
                if (res.ok) {
                    const data = await res.json().catch(() => ({}));
                    submitTextEl.textContent = t('client_public.auth.authenticated', null, 'Authenticated');


                    const rawNext = new URLSearchParams(window.location.search).get('next');
                    const safeNext = window.DeadHookHud?.sanitizeNextPath
                        ? window.DeadHookHud.sanitizeNextPath(rawNext, '/dashboard')
                        : '/dashboard';
                    const target2fa = safeNext !== '/dashboard' ? `/auth/2fa?next=${encodeURIComponent(safeNext)}` : '/auth/2fa';
                    window.location.href = data.requires_2fa ? target2fa : safeNext;
                    return;
                }
                alertBox.textContent = await readApiError(res, t('client_public.login.invalid_credentials', null, 'Invalid email or password.'));
                alertBox.classList.remove('hidden');
                window.DeadHookHud?.triggerShake('auth-frame');
            } catch (err) {
                alertBox.textContent = t('client_public.auth.network_error', null, 'Network error. Please try again.');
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
