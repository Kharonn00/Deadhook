// DeadHook page script for reset_password.html
// Extracted verbatim from the inline <script> in this template (Wave 3
// externalization). Jinja {# ... #} comments were stripped; everything
// else is byte-identical. Classic script (no defer/module): ordering vs
// app-core.js is preserved by its position in the template body.
    (function () {
        const form = document.getElementById('reset-form');
        const tokenInput = document.getElementById('reset-token');

        if (window.history && typeof window.history.replaceState === 'function') {
            window.history.replaceState(null, '', window.location.pathname);
        }
        const pwInput = document.getElementById('new_password');
        const confirmInput = document.getElementById('confirm_password');
        const alertBox = document.getElementById('error-alert');
        const infoBox = document.getElementById('info-alert');
        const submitBtn = document.getElementById('submit-btn');
        const submitTextEl = document.getElementById('submit-text');
        const doneActions = document.getElementById('done-actions');

        form.addEventListener('submit', async (e) => {
            e.preventDefault();
            alertBox.classList.add('hidden');
            infoBox.classList.add('hidden');

            if (pwInput.value !== confirmInput.value) {
                alertBox.textContent = 'Passwords do not match.';
                alertBox.classList.remove('hidden');
                window.DeadHookHud?.triggerShake('auth-frame');
                return;
            }

            pwInput.disabled = true;
            confirmInput.disabled = true;
            submitBtn.disabled = true;
            submitTextEl.textContent = 'Updating...';

            try {

                const res = await fetch('/auth/password-reset/confirm', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        token: tokenInput.value,
                        new_password: pwInput.value,
                    }),
                });
                if (res.ok) {
                    const data = await res.json().catch(() => ({}));
                    form.classList.add('hidden');
                    infoBox.textContent = data.message || 'Password updated successfully.';
                    infoBox.classList.remove('hidden');
                    doneActions.classList.remove('hidden');
                    return;
                }
                alertBox.textContent = await readApiError(res, 'Could not reset password.');
                alertBox.classList.remove('hidden');
                window.DeadHookHud?.triggerShake('auth-frame');
            } catch (err) {
                alertBox.textContent = 'Network error. Please try again.';
                alertBox.classList.remove('hidden');
                window.DeadHookHud?.triggerShake('auth-frame');
            }

            pwInput.disabled = false;
            confirmInput.disabled = false;
            submitBtn.disabled = false;
            submitTextEl.textContent = 'Update Password';
        });
    })();
