// DeadHook page script for otp_login.html
// Extracted verbatim from the inline <script> in this template (Wave 3
// externalization). Jinja {# ... #} comments were stripped; everything
// else is byte-identical. Classic script (no defer/module): ordering vs
// app-core.js is preserved by its position in the template body.
    (function () {
        const t = typeof window.dhT === 'function' ? window.dhT : (_k, v, f) => {
            if (typeof f !== 'string') return '';
            if (!v) return f;
            return f.replace(/\{([a-zA-Z0-9_]+)\}/g, (m, k) => (v[k] !== undefined ? String(v[k]) : m));
        };
        const requestForm = document.getElementById('request-otp-form');
        const verifyForm = document.getElementById('verify-otp-form');
        const emailInput = document.getElementById('email');
        const otpInput = document.getElementById('otp-code');
        const alertBox = document.getElementById('error-alert');
        const infoBox = document.getElementById('info-alert');
        const sendBtn = document.getElementById('send-btn');
        const sendTextEl = document.getElementById('send-text');
        const verifyBtn = document.getElementById('verify-btn');
        const verifyTextEl = document.getElementById('verify-text');
        const countdownEl = document.getElementById('otp-countdown');
        const attemptsBadge = document.getElementById('otp-attempts-badge');

        let activeEmail = '';
        let remainingSec = 300;
        let remainingAttempts = 3;
        let countdownTimer = null;

        function startCountdown() {
            if (countdownTimer) window.clearInterval(countdownTimer);
            remainingSec = 300;
            countdownTimer = window.setInterval(() => {
                remainingSec = Math.max(0, remainingSec - 1);
                const mm = String(Math.floor(remainingSec / 60)).padStart(2, '0');
                const ss = String(remainingSec % 60).padStart(2, '0');
                countdownEl.textContent = mm + ':' + ss;
                if (remainingSec === 0) {
                    window.clearInterval(countdownTimer);
                    verifyBtn.disabled = true;
                    alertBox.textContent = t('client_public.otp.pin_expired', null, 'PIN window expired. Reload to request a fresh PIN.');
                    alertBox.classList.remove('hidden');
                }
            }, 1000);
        }

        requestForm.addEventListener('submit', async (e) => {
            e.preventDefault();
            const email = emailInput.value.trim();
            alertBox.classList.add('hidden');
            infoBox.classList.add('hidden');
            emailInput.disabled = true;
            sendBtn.disabled = true;
            sendTextEl.textContent = t('client_public.auth.sending', null, 'Sending...');

            try {
                const res = await fetch('/auth/otp/request', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ email })
                });
                if (res.ok) {
                    const data = await res.json().catch(() => ({}));
                    activeEmail = email;
                    infoBox.textContent = data.message || t('client_public.otp.inbox_notice', null, 'Check your inbox for the 6-digit PIN.');
                    infoBox.classList.remove('hidden');
                    requestForm.classList.add('hidden');
                    verifyForm.classList.remove('hidden');
                    otpInput.focus();
                    startCountdown();
                    return;
                }
                alertBox.textContent = await readApiError(res, t('client_public.otp.dispatch_failed', null, 'Could not dispatch PIN.'));
                alertBox.classList.remove('hidden');
                window.DeadHookHud?.triggerShake('auth-frame');
            } catch (err) {
                alertBox.textContent = t('client_public.auth.network_error', null, 'Network error. Please try again.');
                alertBox.classList.remove('hidden');
                window.DeadHookHud?.triggerShake('auth-frame');
            }

            emailInput.disabled = false;
            sendBtn.disabled = false;
            const sendDefault = t('client_public.otp.send_default', null, 'Send 6-Digit PIN');
            if (window.DeadHookHud?.scramble) {
                window.DeadHookHud.scramble(sendTextEl, sendDefault, 180);
            } else {
                sendTextEl.textContent = sendDefault;
            }
        });

        verifyForm.addEventListener('submit', async (e) => {
            e.preventDefault();
            const code = otpInput.value.trim();
            alertBox.classList.add('hidden');
            otpInput.disabled = true;
            verifyBtn.disabled = true;
            verifyTextEl.textContent = t('client_public.auth.verifying', null, 'Verifying...');

            // A 429 must not burn an attempt. Honor Retry-After and re-enable
            // the form when the wait window elapses.
            let retryWaitSec = 0;
            try {
                const res = await fetch('/auth/otp/verify', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ email: activeEmail, code })
                });
                if (res.ok) {
                    const data = await res.json().catch(() => ({}));


                    const rawNext = new URLSearchParams(window.location.search).get('next');
                    const safeNext = window.DeadHookHud?.sanitizeNextPath
                        ? window.DeadHookHud.sanitizeNextPath(rawNext, '/dashboard')
                        : '/dashboard';
                    const target2fa = safeNext !== '/dashboard' ? `/auth/2fa?next=${encodeURIComponent(safeNext)}` : '/auth/2fa';
                    window.location.href = data.requires_2fa ? target2fa : safeNext;
                    return;
                }
                const waitHeader = parseInt(res.headers.get('retry-after'), 10);
                if (res.status === 429) {
                    retryWaitSec = Number.isFinite(waitHeader) ? Math.max(0, waitHeader) : 0;
                    const waitMsg = retryWaitSec > 0
                        ? t('client_public.otp.rate_limited_retry', { seconds: retryWaitSec }, `Too many attempts. Please wait ${retryWaitSec} seconds.`)
                        : t('client_public.otp.rate_limited', null, 'Too many attempts. Please wait before trying again.');
                    alertBox.textContent = await readApiError(res, waitMsg);
                } else {
                    remainingAttempts = Math.max(0, remainingAttempts - 1);
                    attemptsBadge.textContent = t('client_public.otp.attempts_badge', { remaining: remainingAttempts }, `${remainingAttempts}/3 ATTEMPTS`);
                    alertBox.textContent = await readApiError(res, t('client_public.otp.invalid_pin', null, 'Invalid or expired PIN.'));
                }
                alertBox.classList.remove('hidden');
                window.DeadHookHud?.triggerShake('auth-frame');
            } catch (err) {
                alertBox.textContent = t('client_public.auth.network_error', null, 'Network error. Please try again.');
                alertBox.classList.remove('hidden');
                window.DeadHookHud?.triggerShake('auth-frame');
            }

            if (retryWaitSec > 0) {
                // Rate-limited: keep the form locked for the Retry-After window.
                verifyBtn.disabled = true;
                verifyTextEl.textContent = t('client_public.auth.waiting', null, 'Please wait...');
                window.setTimeout(() => {
                    otpInput.disabled = remainingAttempts === 0;
                    verifyBtn.disabled = remainingAttempts === 0;
                    verifyTextEl.textContent = t('client_public.otp.verify_default', null, 'Verify & Log In');
                    if (!otpInput.disabled) otpInput.focus();
                }, retryWaitSec * 1000);
                return;
            }

            otpInput.disabled = false;
            verifyBtn.disabled = remainingAttempts === 0;
            const verifyDefault = t('client_public.otp.verify_default', null, 'Verify & Log In');
            if (window.DeadHookHud?.scramble) {
                window.DeadHookHud.scramble(verifyTextEl, verifyDefault, 180);
            } else {
                verifyTextEl.textContent = verifyDefault;
            }
        });
    })();
