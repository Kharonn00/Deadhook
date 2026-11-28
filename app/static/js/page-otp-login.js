// DeadHook page script for otp_login.html
// Extracted verbatim from the inline <script> in this template (Wave 3
// externalization). Jinja {# ... #} comments were stripped; everything
// else is byte-identical. Classic script (no defer/module): ordering vs
// app-core.js is preserved by its position in the template body.
    (function () {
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
                    alertBox.textContent = 'PIN window expired. Reload to request a fresh PIN.';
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
            sendTextEl.textContent = 'Sending...';

            try {
                const res = await fetch('/auth/otp/request', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ email })
                });
                if (res.ok) {
                    const data = await res.json().catch(() => ({}));
                    activeEmail = email;
                    infoBox.textContent = data.message || 'Check your inbox for the 6-digit PIN.';
                    infoBox.classList.remove('hidden');
                    requestForm.classList.add('hidden');
                    verifyForm.classList.remove('hidden');
                    otpInput.focus();
                    startCountdown();
                    return;
                }
                alertBox.textContent = await readApiError(res, 'Could not dispatch PIN.');
                alertBox.classList.remove('hidden');
                window.DeadHookHud?.triggerShake('auth-frame');
            } catch (err) {
                alertBox.textContent = 'Network error. Please try again.';
                alertBox.classList.remove('hidden');
                window.DeadHookHud?.triggerShake('auth-frame');
            }

            emailInput.disabled = false;
            sendBtn.disabled = false;
            if (window.DeadHookHud?.scramble) {
                window.DeadHookHud.scramble(sendTextEl, 'Send 6-Digit PIN', 180);
            } else {
                sendTextEl.textContent = 'Send 6-Digit PIN';
            }
        });

        verifyForm.addEventListener('submit', async (e) => {
            e.preventDefault();
            const code = otpInput.value.trim();
            alertBox.classList.add('hidden');
            otpInput.disabled = true;
            verifyBtn.disabled = true;
            verifyTextEl.textContent = 'Verifying...';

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
                remainingAttempts = Math.max(0, remainingAttempts - 1);
                attemptsBadge.textContent = `${remainingAttempts}/3 ATTEMPTS`;
                alertBox.textContent = await readApiError(res, 'Invalid or expired PIN.');
                alertBox.classList.remove('hidden');
                window.DeadHookHud?.triggerShake('auth-frame');
            } catch (err) {
                alertBox.textContent = 'Network error. Please try again.';
                alertBox.classList.remove('hidden');
                window.DeadHookHud?.triggerShake('auth-frame');
            }

            otpInput.disabled = false;
            verifyBtn.disabled = remainingAttempts === 0;
            if (window.DeadHookHud?.scramble) {
                window.DeadHookHud.scramble(verifyTextEl, 'Verify & Log In', 180);
            } else {
                verifyTextEl.textContent = 'Verify & Log In';
            }
        });
    })();
