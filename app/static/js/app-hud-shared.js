// DeadHook page script for base.html
// Extracted verbatim from the inline <script> in this template (Wave 3
// externalization). Jinja {# ... #} comments were stripped; everything
// else is byte-identical. Classic script (no defer/module): ordering vs
// app-core.js is preserved by its position in the template body.
                    (function () {
                        const t = typeof window.dhT === 'function' ? window.dhT : (_k, _v, f) => f;
                        const btn = document.getElementById('resend-verify-btn');
                        if (!btn) return;
                        btn.addEventListener('click', async () => {
                            btn.disabled = true;
                            const orig = btn.textContent;
                            btn.textContent = t('client_app.verify_banner.sending', null, 'Sending...');
                            try {
                                const res = await fetch('/auth/verify-email/resend', { method: 'POST' });
                                if (res.ok) {
                                    const data = await res.json().catch(() => ({}));
                                    window.showToast?.(data.message || t('client_app.verify_banner.sent', null, 'Verification email sent.'));
                                } else {
                                    const errMsg = window.readApiError
                                        ? await window.readApiError(res, t('client_app.verify_banner.send_failed', null, 'Could not send verification email.'))
                                        : t('client_app.verify_banner.send_failed', null, 'Could not send verification email.');
                                    window.showToast?.(errMsg, 'error');
                                }
                            } catch (err) {
                                window.showToast?.(t('client_app.verify_banner.network_error', null, 'Network error. Please try again.'), 'error');
                            }
                            btn.disabled = false;
                            btn.textContent = orig;
                        });
                    })();
