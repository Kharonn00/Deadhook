// DeadHook page script for forgot_password.html
// Extracted verbatim from the inline <script> in this template (Wave 3
// externalization). Jinja {# ... #} comments were stripped; everything
// else is byte-identical. Classic script (no defer/module): ordering vs
// app-core.js is preserved by its position in the template body.
    (function () {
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
            submitTextEl.textContent = 'Sending...';

            try {
                const res = await fetch('/auth/password-reset/request', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ email: emailInput.value.trim() }),
                });
                if (res.ok) {
                    const data = await res.json().catch(() => ({}));

                    infoBox.textContent = data.message || 'Check your inbox for a password reset link.';
                    infoBox.classList.remove('hidden');
                    submitTextEl.textContent = 'Link Sent';
                    return;
                }
                alertBox.textContent = await readApiError(res, 'Could not send reset link.');
                alertBox.classList.remove('hidden');
                window.DeadHookHud?.triggerShake('auth-frame');
            } catch (err) {
                alertBox.textContent = 'Network error. Please try again.';
                alertBox.classList.remove('hidden');
                window.DeadHookHud?.triggerShake('auth-frame');
            }

            emailInput.disabled = false;
            submitBtn.disabled = false;
            submitTextEl.textContent = 'Send Reset Link';
        });
    })();
