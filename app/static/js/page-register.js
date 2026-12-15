// DeadHook page script for register.html
// Extracted verbatim from the inline <script> in this template (Wave 3
// externalization). Jinja {# ... #} comments were stripped; everything
// else is byte-identical. Classic script (no defer/module): ordering vs
// app-core.js is preserved by its position in the template body.
    (function () {
        const t = typeof window.dhT === 'function' ? window.dhT : (_k, _v, f) => f;
        const form = document.getElementById('register-form');
        const fullNameInput = document.getElementById('full_name');
        const emailInput = document.getElementById('email');
        const passwordInput = document.getElementById('password');
        const termsInput = document.getElementById('terms_accepted');
        const entropyStatus = document.getElementById('entropy-status');
        const entropySegs = Array.from(document.querySelectorAll('[data-entropy-seg]'));
        const alertBox = document.getElementById('error-alert');
        const submitBtn = document.getElementById('submit-btn');
        const submitTextEl = document.getElementById('submit-text');
        const DEFAULT_LABEL = t('client_public.register.submit_default', null, 'Create Account');

        function setControlsDisabled(disabled) {
            fullNameInput.disabled = disabled;
            emailInput.disabled = disabled;
            passwordInput.disabled = disabled;
            if (termsInput) termsInput.disabled = disabled;
            submitBtn.disabled = disabled;
        }

        function updateEntropyMeter() {
            const pw = passwordInput.value || '';
            const checks = [
                pw.length >= 8,
                pw.length >= 12,
                /[a-z]/.test(pw) && /[A-Z]/.test(pw) && /\d/.test(pw),
                /[^A-Za-z0-9]/.test(pw),
            ];
            const score = checks.filter(Boolean).length;
            let label = t('client_public.register.entropy_min', null, 'Entropy: Enter at least 8 characters');
            let activeColor = 'var(--dh-crimson)';
            let textColor = 'var(--dh-text-muted)';

            if (pw.length >= 8 && score >= 4) {
                label = t('client_public.register.entropy_hardened', null, 'Entropy: Hardened');
                activeColor = 'var(--dh-emerald)';
                textColor = 'var(--dh-emerald)';
            } else if (pw.length >= 8 && score >= 2) {
                label = t('client_public.register.entropy_nominal', null, 'Entropy: Nominal');
                activeColor = 'var(--dh-amber)';
                textColor = 'var(--dh-amber)';
            } else if (pw.length > 0) {
                label = t('client_public.register.entropy_insufficient', null, 'Entropy: Insufficient');
                textColor = 'var(--dh-crimson)';
            }

            entropySegs.forEach((seg, idx) => {
                seg.style.backgroundColor = idx < score ? activeColor : 'rgba(255, 255, 255, 0.1)';
            });
            entropyStatus.textContent = label;
            entropyStatus.style.color = textColor;
        }

        passwordInput.addEventListener('input', updateEntropyMeter);
        updateEntropyMeter();

        form.addEventListener('submit', async (e) => {
            e.preventDefault();
            alertBox.classList.add('hidden');
            if (termsInput && !termsInput.checked) {
                alertBox.textContent = t(
                    'client_public.register.terms_required',
                    null,
                    'You must agree to the Terms of Service and Privacy Policy to create an account.'
                );
                alertBox.classList.remove('hidden');
                window.DeadHookHud?.triggerShake('auth-frame');
                termsInput.focus();
                return;
            }
            setControlsDisabled(true);
            submitTextEl.textContent = t('client_public.register.provisioning', null, 'Provisioning...');

            try {
                const res = await fetch('/auth/register', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        full_name: fullNameInput.value.trim() || null,
                        email: emailInput.value.trim(),
                        password: passwordInput.value,
                        terms_accepted: termsInput ? Boolean(termsInput.checked) : true,
                    })
                });
                if (res.ok) {
                    submitTextEl.textContent = t('client_public.register.account_ready', null, 'Account Ready');

                    // P1-3: honor the ?plan=pro funnel from the landing/transform
                    // CTAs. Registration already set the session cookie, so the
                    // checkout call authenticates immediately.
                    const planParam = new URLSearchParams(window.location.search).get('plan');
                    if (planParam === 'pro') {
                        try {
                            const coRes = await fetch('/api/billing/checkout', { method: 'POST' });
                            if (coRes.ok) {
                                const co = await coRes.json().catch(() => ({}));
                                if (co && co.checkout_url) {
                                    submitTextEl.textContent = t('client_public.register.redirect_checkout', null, 'Redirecting to checkout...');
                                    window.location.href = co.checkout_url;
                                    return;
                                }
                            } else {
                                const coErr = await readApiError(coRes, t('client_public.register.checkout_failed', null, 'Account created, but Stripe checkout could not be started.'));
                                try { sessionStorage.setItem('dh_flash', JSON.stringify({ msg: coErr, type: 'error' })); } catch (_) {}
                            }
                        } catch (_) {
                            const coNetErr = t('client_public.register.checkout_failed', null, 'Account created, but Stripe checkout could not be started.');
                            try { sessionStorage.setItem('dh_flash', JSON.stringify({ msg: coNetErr, type: 'error' })); } catch (_) {}
                        }
                    }

                    const rawNext = new URLSearchParams(window.location.search).get('next');
                    const safeNext = window.DeadHookHud?.sanitizeNextPath
                        ? window.DeadHookHud.sanitizeNextPath(rawNext, '/dashboard')
                        : '/dashboard';
                    window.location.href = safeNext;
                    return;
                }
                alertBox.textContent = await readApiError(res, t('client_public.register.failed', null, 'Registration failed.'));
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
