// DeadHook page script for two_factor.html
// Extracted verbatim from the inline <script> in this template (Wave 3
// externalization). Jinja {# ... #} comments were stripped; everything
// else is byte-identical. Classic script (no defer/module): ordering vs
// app-core.js is preserved by its position in the template body.
    (function () {
        const t = typeof window.dhT === 'function' ? window.dhT : (_k, _v, f) => f;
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
                modeLabel.textContent = t('client_public.two_factor.recovery_label', null, 'Emergency Recovery PIN');
                toggleBtn.textContent = t('client_public.two_factor.use_totp_btn', null, 'Use 6-digit TOTP');
                codeInput.setAttribute('inputmode', 'text');
                codeInput.setAttribute('autocomplete', 'off');
                codeInput.placeholder = 'xxxx-xxxx';
            } else {
                modeLabel.textContent = t('client_public.two_factor.totp_label', null, '6-Digit TOTP Code');
                toggleBtn.textContent = t('client_public.two_factor.use_recovery_btn', null, 'Use recovery PIN');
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
            submitTextEl.textContent = t('client_public.auth.verifying', null, 'Verifying...');

            let retryWaitSec = 0;
            try {
                const res = await fetch('/auth/2fa', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ code })
                });
                if (res.ok) {
                    submitTextEl.textContent = t('client_public.auth.authenticated', null, 'Authenticated');

                    const rawNext = new URLSearchParams(window.location.search).get('next');
                    const safeNext = window.DeadHookHud?.sanitizeNextPath
                        ? window.DeadHookHud.sanitizeNextPath(rawNext, '/dashboard')
                        : '/dashboard';
                    window.location.href = safeNext;
                    return;
                }
                if (res.status === 429) {
                    const ra = parseInt(res.headers.get('Retry-After') || '0', 10);
                    if (Number.isFinite(ra) && ra > 0) retryWaitSec = ra;
                }
                alertBox.textContent = await readApiError(res, t('client_public.two_factor.invalid_code', null, 'Invalid 2FA code.'));
                alertBox.classList.remove('hidden');
                window.DeadHookHud?.triggerShake('auth-frame');
            } catch (err) {
                alertBox.textContent = t('client_public.auth.network_error', null, 'Network error. Please try again.');
                alertBox.classList.remove('hidden');
                window.DeadHookHud?.triggerShake('auth-frame');
            }

            if (retryWaitSec > 0) {
                submitBtn.disabled = true;
                submitTextEl.textContent = t('client_public.auth.waiting', null, 'Please wait...');
                window.setTimeout(() => {
                    codeInput.disabled = false;
                    submitBtn.disabled = false;
                    submitTextEl.textContent = t('client_public.two_factor.verify_default', null, 'Verify & Continue');
                    codeInput.focus();
                }, retryWaitSec * 1000);
                return;
            }

            codeInput.disabled = false;
            submitBtn.disabled = false;
            const verifyDefault = t('client_public.two_factor.verify_default', null, 'Verify & Continue');
            if (window.DeadHookHud?.scramble) {
                window.DeadHookHud.scramble(submitTextEl, verifyDefault, 180);
            } else {
                submitTextEl.textContent = verifyDefault;
            }
        });
    })();
