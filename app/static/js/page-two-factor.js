// DeadHook page script for two_factor.html
// Extracted verbatim from the inline <script> in this template (Wave 3
// externalization). Jinja {# ... #} comments were stripped; everything
// else is byte-identical. Classic script (no defer/module): ordering vs
// app-core.js is preserved by its position in the template body.
    (function () {
        const form = document.getElementById('two-factor-form');
        const codeInput = document.getElementById('code');
        const toggleBtn = document.getElementById('toggle-recovery-btn');
        const modeLabel = document.getElementById('mode-label');
        const alertBox = document.getElementById('error-alert');
        const submitBtn = document.getElementById('submit-btn');
        const submitTextEl = document.getElementById('submit-text');
        let recoveryMode = false;

        toggleBtn.addEventListener('click', () => {
            recoveryMode = !recoveryMode;
            alertBox.classList.add('hidden');
            codeInput.value = '';
            if (recoveryMode) {
                modeLabel.textContent = 'Emergency Recovery PIN';
                toggleBtn.textContent = 'Use 6-digit TOTP';
                codeInput.setAttribute('inputmode', 'text');
                codeInput.setAttribute('autocomplete', 'off');
                codeInput.placeholder = 'xxxx-xxxx';
            } else {
                modeLabel.textContent = '6-Digit TOTP Code';
                toggleBtn.textContent = 'Use recovery PIN';
                codeInput.setAttribute('inputmode', 'numeric');
                codeInput.setAttribute('autocomplete', 'one-time-code');
                codeInput.placeholder = '123456';
            }
            codeInput.focus();
        });

        form.addEventListener('submit', async (e) => {
            e.preventDefault();
            const code = codeInput.value.trim();
            alertBox.classList.add('hidden');
            codeInput.disabled = true;
            submitBtn.disabled = true;
            submitTextEl.textContent = 'Verifying...';

            try {
                const res = await fetch('/auth/2fa', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ code })
                });
                if (res.ok) {
                    submitTextEl.textContent = 'Authenticated';

                    const rawNext = new URLSearchParams(window.location.search).get('next');
                    const safeNext = window.DeadHookHud?.sanitizeNextPath
                        ? window.DeadHookHud.sanitizeNextPath(rawNext, '/dashboard')
                        : '/dashboard';
                    window.location.href = safeNext;
                    return;
                }
                alertBox.textContent = await readApiError(res, 'Invalid 2FA code.');
                alertBox.classList.remove('hidden');
                window.DeadHookHud?.triggerShake('auth-frame');
            } catch (err) {
                alertBox.textContent = 'Network error. Please try again.';
                alertBox.classList.remove('hidden');
                window.DeadHookHud?.triggerShake('auth-frame');
            }

            codeInput.disabled = false;
            submitBtn.disabled = false;
            if (window.DeadHookHud?.scramble) {
                window.DeadHookHud.scramble(submitTextEl, 'Verify & Continue', 180);
            } else {
                submitTextEl.textContent = 'Verify & Continue';
            }
        });
    })();
