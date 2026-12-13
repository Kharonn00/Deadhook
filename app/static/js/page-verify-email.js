// DeadHook page script for verify_email.html
// Extracted verbatim from the inline <script> in this template (Wave 3
// externalization). Jinja {# ... #} comments were stripped; everything
// else is byte-identical. Classic script (no defer/module): ordering vs
// app-core.js is preserved by its position in the template body.
    (function () {
        const t = typeof window.dhT === 'function' ? window.dhT : (_k, _v, f) => f;
        const form = document.getElementById('verify-email-form');
        const tokenInput = document.getElementById('verify-token');

        if (window.history && typeof window.history.replaceState === 'function') {
            window.history.replaceState(null, '', window.location.pathname);
        }
        const alertBox = document.getElementById('error-alert');
        const infoBox = document.getElementById('info-alert');
        const submitBtn = document.getElementById('submit-btn');
        const submitTextEl = document.getElementById('submit-text');
        const doneActions = document.getElementById('done-actions');

        form.addEventListener('submit', async (e) => {
            e.preventDefault();
            alertBox.classList.add('hidden');
            infoBox.classList.add('hidden');
            submitBtn.disabled = true;
            submitTextEl.textContent = t('client_public.auth.verifying', null, 'Verifying...');

            // Pre-validate the token length: the server schema requires at
            // least 16 characters, and sending a short token returns a raw
            // Pydantic 422 ("Token: String should have at least 16
            // characters") instead of the friendly invalid-link copy.
            const tokenValue = tokenInput.value.trim();
            if (tokenValue.length < 16 || tokenValue.length > 256) {
                alertBox.textContent = t('client_public.verify_email.invalid_link', null, 'Invalid or expired verification link.');
                alertBox.classList.remove('hidden');
                window.DeadHookHud?.triggerShake('auth-frame');
                submitBtn.disabled = false;
                submitTextEl.textContent = t('client_public.verify_email.submit_default', null, 'Verify Email Address');
                return;
            }

            try {
                const res = await fetch('/auth/verify-email', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ token: tokenValue }),
                });
                if (res.ok) {
                    const data = await res.json().catch(() => ({}));
                    form.classList.add('hidden');
                    infoBox.textContent = data.message || t('client_public.verify_email.verified_success', null, 'Email address verified.');
                    infoBox.classList.remove('hidden');
                    doneActions.classList.remove('hidden');
                    return;
                }
                alertBox.textContent = await readApiError(res, t('client_public.verify_email.invalid_link', null, 'Invalid or expired verification link.'));
                alertBox.classList.remove('hidden');
                window.DeadHookHud?.triggerShake('auth-frame');
            } catch (err) {
                alertBox.textContent = t('client_public.auth.network_error', null, 'Network error. Please try again.');
                alertBox.classList.remove('hidden');
                window.DeadHookHud?.triggerShake('auth-frame');
            }

            submitBtn.disabled = false;
            submitTextEl.textContent = t('client_public.verify_email.submit_default', null, 'Verify Email Address');
        });
    })();
