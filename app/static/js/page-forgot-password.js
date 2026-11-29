// DeadHook page script for forgot_password.html
// Extracted verbatim from the inline <script> in this template (Wave 3
// externalization). Jinja {# ... #} comments were stripped; everything
// else is byte-identical. Classic script (no defer/module): ordering vs
// app-core.js is preserved by its position in the template body.
    (function () {
        const t = typeof window.dhT === 'function' ? window.dhT : (_k, _v, f) => f;
        const form = document.getElementById('forgot-form');
        const emailInput = document.getElementById('email');
        const alertBox = document.getElementById('error-alert');
        const infoBox = document.getElementById('info-alert');
        const submitBtn = document.getElementById('submit-btn');
        const submitTextEl = document.getElementById('submit-text');

        form.addEventListener('submit', async (e) => {
            e.preventDefault();
            alertBox.classList.add('hidden');
            infoBox.classList.add('hidden');
            emailInput.disabled = true;
            submitBtn.disabled = true;
            submitTextEl.textContent = t('client_public.auth.sending', null, 'Sending...');

            try {
                const res = await fetch('/auth/password-reset/request', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ email: emailInput.value.trim() }),
                });
                if (res.ok) {
                    const data = await res.json().catch(() => ({}));

                    infoBox.textContent = data.message || t('client_public.forgot.inbox_notice', null, 'Check your inbox for a password reset link.');
                    infoBox.classList.remove('hidden');
                    submitTextEl.textContent = t('client_public.forgot.link_sent', null, 'Link Sent');
                    return;
                }
                alertBox.textContent = await readApiError(res, t('client_public.forgot.send_failed', null, 'Could not send reset link.'));
                alertBox.classList.remove('hidden');
                window.DeadHookHud?.triggerShake('auth-frame');
            } catch (err) {
                alertBox.textContent = t('client_public.auth.network_error', null, 'Network error. Please try again.');
                alertBox.classList.remove('hidden');
                window.DeadHookHud?.triggerShake('auth-frame');
            }

            emailInput.disabled = false;
            submitBtn.disabled = false;
            submitTextEl.textContent = t('client_public.forgot.submit_default', null, 'Send Reset Link');
        });
    })();
