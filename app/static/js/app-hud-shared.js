// DeadHook page script for base.html
// Extracted verbatim from the inline <script> in this template (Wave 3
// externalization). Jinja {# ... #} comments were stripped; everything
// else is byte-identical. Classic script (no defer/module): ordering vs
// app-core.js is preserved by its position in the template body.
                    (function () {
                        const btn = document.getElementById('resend-verify-btn');
                        if (!btn) return;
                        btn.addEventListener('click', async () => {
                            btn.disabled = true;
                            const orig = btn.textContent;
                            btn.textContent = 'Sending...';
                            try {
                                const res = await fetch('/auth/verify-email/resend', { method: 'POST' });
                                if (res.ok) {
                                    const data = await res.json().catch(() => ({}));
                                    window.showToast?.(data.message || 'Verification email sent.');
                                } else {
                                    const errMsg = window.readApiError
                                        ? await window.readApiError(res, 'Could not send verification email.')
                                        : 'Could not send verification email.';
                                    window.showToast?.(errMsg, 'error');
                                }
                            } catch (err) {
                                window.showToast?.('Network error. Please try again.', 'error');
                            }
                            btn.disabled = false;
                            btn.textContent = orig;
                        });
                    })();
