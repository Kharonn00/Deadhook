// DeadHook page script for endpoints.html
// Extracted verbatim from the inline <script> in this template (Wave 3
// externalization). Jinja {# ... #} comments were stripped; everything
// else is byte-identical. Classic script (no defer/module): ordering vs
// app-core.js is preserved by its position in the template body.
    const _epT = typeof window.dhT === 'function' ? window.dhT : (_k, v, f) => {
        if (typeof f !== 'string') return '';
        if (!v) return f;
        return f.replace(/\{([a-zA-Z0-9_]+)\}/g, (m, k) => (v[k] !== undefined ? String(v[k]) : m));
    };

    function _epFormatDate(isoStr, opts) {
        if (window.DeadHookI18n && typeof window.DeadHookI18n.formatDateTime === 'function') {
            return window.DeadHookI18n.formatDateTime(isoStr, opts);
        }
        return new Date(isoStr).toLocaleString();
    }

    function openDialogEl(dlg) {
        if (!dlg) return;
        if (typeof dlg.showModal === 'function' && !dlg.open) {
            dlg.showModal();
        }
    }

    function closeDialogEl(dlg) {
        if (!dlg) return;
        if (typeof dlg.close === 'function' && dlg.open) {
            dlg.close();
        }
    }

    document.addEventListener('DOMContentLoaded', () => {
        const nameInput = document.getElementById('ep-name');
        const slugInput = document.getElementById('ep-slug');
        let slugManuallyEdited = false;

        if (slugInput) {
            slugInput.addEventListener('input', () => {
                slugManuallyEdited = slugInput.value.trim().length > 0;
            });
        }
        if (nameInput && slugInput) {
            nameInput.addEventListener('input', () => {
                if (slugManuallyEdited) return;
                slugInput.value = nameInput.value
                    .normalize('NFD')
                    .replace(/[\u0300-\u036f]/g, '')
                    .toLowerCase()
                    .replace(/[^a-z0-9_-]+/g, '-')
                    .replace(/^-+|-+$/g, '')
                    .slice(0, 48);
            });
        }

        const flashConfigEl = document.getElementById('dh-endpoints-config');
        let flashConfig = {};
        if (flashConfigEl && flashConfigEl.textContent) {
            try {
                flashConfig = JSON.parse(flashConfigEl.textContent) || {};
            } catch (_) {
                flashConfig = {};
            }
        }
        const allowedOauthProviders = new Set(['github', 'google']);
        const linkedProvider = typeof flashConfig.flashOauthLinked === 'string'
            && allowedOauthProviders.has(flashConfig.flashOauthLinked.toLowerCase())
            ? flashConfig.flashOauthLinked.toLowerCase()
            : null;
        const oauthErr = typeof flashConfig.flashError === 'string' && flashConfig.flashError.trim()
            ? flashConfig.flashError.trim()
            : null;

        if (linkedProvider) {
            showToast(_epT('client_app.endpoints.oauth_linked_toast', { provider: linkedProvider.toUpperCase() }, `${linkedProvider.toUpperCase()} account linked successfully`));
        } else if (oauthErr) {
            showToast(oauthErr, 'error');
        }

        const params = new URLSearchParams(window.location.search);
        if (params.has('oauth_linked') || params.has('error')) {
            params.delete('oauth_linked');
            params.delete('error');
            const nextQs = params.toString();
            const nextUrl = window.location.pathname + (nextQs ? `?${nextQs}` : '') + window.location.hash;
            window.history.replaceState({}, '', nextUrl);
        }

        ['delete-ep-modal', 'delete-account-modal', 'dest-modal', 'transform-modal', 'schema-modal'].forEach((id) => {
            const dlg = document.getElementById(id);
            if (dlg) {
                window.DeadHookHud?.enableLightDismissFallback(dlg);
            }
        });

        ['key-modal', 'signing-secret-modal'].forEach((id) => {
            const dlg = document.getElementById(id);
            if (!dlg) return;
            let mouseDownOnBackdrop = false;
            dlg.addEventListener('mousedown', (e) => {
                mouseDownOnBackdrop = (e.target === dlg);
            });
            dlg.addEventListener('click', (e) => {
                if (mouseDownOnBackdrop && e.target === dlg) closeDialogEl(dlg);
                mouseDownOnBackdrop = false;
            });
        });

        const keyModal = document.getElementById('key-modal');
        if (keyModal) {
            keyModal.addEventListener('close', () => {
                if (keyModal.open) return;
                clearKeyModalSecrets();
                document.getElementById('key-revealed-view')?.classList.add('hidden');
                document.getElementById('key-create-form-view')?.classList.remove('hidden');
            });
        }

        const signingModal = document.getElementById('signing-secret-modal');
        if (signingModal) {
            signingModal.addEventListener('close', () => {
                if (signingModal.open) return;
                const valEl = document.getElementById('rotated-signing-secret-val');
                if (valEl) {
                    valEl.value = '';
                    valEl.removeAttribute('value');
                }
            });
        }

        const deleteAccountModal = document.getElementById('delete-account-modal');
        if (deleteAccountModal) {
            deleteAccountModal.addEventListener('close', () => {
                if (deleteAccountModal.open) return;
                clearDeleteAccountInputs();
                const errEl = document.getElementById('delete-account-error');
                if (errEl) {
                    errEl.hidden = true;
                    errEl.textContent = '';
                }
            });
        }

        const delInput = document.getElementById('delete-ep-confirm-input');
        const delBtn = document.getElementById('delete-ep-confirm-btn');
        if (delInput && delBtn) {
            delInput.addEventListener('input', () => {
                const expectedSlug = String(pendingDeleteEndpoint.slug || '').trim().toLowerCase();
                delBtn.disabled = !expectedSlug || delInput.value.trim().toLowerCase() !== expectedSlug;
            });
        }

        loadApiKeys();
        pollEndpointTelemetry();
        setInterval(() => {
            if (!document.hidden) pollEndpointTelemetry();
        }, 15000);

        document.getElementById('create-endpoint-form')?.addEventListener('submit', handleCreateEndpoint);
        document.getElementById('edit-endpoint-form')?.addEventListener('submit', submitEditEndpoint);
        document.getElementById('twofa-enable-form')?.addEventListener('submit', submitEnableTwoFactor);
        document.getElementById('twofa-disable-form')?.addEventListener('submit', submitDisableTwoFactor);
        document.getElementById('dest-add-form')?.addEventListener('submit', submitAddDestination);
        document.getElementById('key-create-form-view')?.addEventListener('submit', (e) => {
            e.preventDefault();
            submitCreateKey();
        });

        document.addEventListener('keydown', (e) => {
            if (e.key === 'Escape') {
                document.querySelectorAll('[data-card-actions-menu][open]').forEach((menu) => {
                    const summary = menu.querySelector('summary');
                    menu.removeAttribute('open');
                    if (summary && typeof summary.focus === 'function') summary.focus();
                });
            }
        });

        document.addEventListener('input', (e) => {
            const el = e.target instanceof Element ? e.target.closest('[data-cli-target-input]') : null;
            if (!el) return;
            updateCliCommand(el.dataset.epId, el.dataset.epSlug, el.dataset.baseUrl, el.value);
        });

        document.addEventListener('click', (e) => {
            const rawTarget = e.target instanceof Element ? e.target : null;
            document.querySelectorAll('[data-card-actions-menu][open]').forEach((menu) => {
                if (!rawTarget || !menu.contains(rawTarget)) menu.removeAttribute('open');
            });
            const btn = rawTarget ? rawTarget.closest('[data-action]') : null;
            if (!btn) return;
            const parentMenu = btn.closest('[data-card-actions-menu]');
            if (parentMenu) parentMenu.removeAttribute('open');
            const action = btn.getAttribute('data-action');
            switch (action) {
                case 'open-edit-ep':
                    openEditEndpointModal(btn.dataset.epId);
                    break;
                case 'close-edit-ep':
                    closeEditEndpointModal();
                    break;
                case 'validate-mtls':
                    validateMtlsInputs(btn.dataset.certId, btn.dataset.keyId, btn.dataset.caId, btn.dataset.resultId);
                    break;
                case 'reset-circuit':
                    resetCircuit(btn.dataset.epId);
                    break;
                case 'toggle-dest':
                    toggleDestination(btn.dataset.epId, btn.dataset.destId, btn.dataset.nextActive === 'true');
                    break;
                case 'toggle-endpoint':
                    toggleEndpoint(btn.dataset.epId, btn.dataset.epName, btn.dataset.nextActive === 'true');
                    break;
                case 'delete-dest':
                    deleteDestination(btn.dataset.epId, btn.dataset.destId, btn.dataset.destName);
                    break;
                case 'open-transform':
                    openTransformModal(btn.dataset.epId, btn.dataset.epName, btn.dataset.epSlug, JSON.parse(btn.dataset.epRules || 'null'));
                    break;
                case 'open-schema':
                    openSchemaModal(btn.dataset.epId, btn.dataset.epName);
                    break;
                case 'open-add-dest':
                    openAddDestinationModal(btn.dataset.epId, btn.dataset.epName);
                    break;
                case 'rotate-signing-secret':
                    rotateSigningSecret(btn.dataset.epId, btn.dataset.epName);
                    break;
                case 'open-delete-ep':
                    openDeleteEndpointModal(btn.dataset.epId, btn.dataset.epName, btn.dataset.epSlug, Number(btn.dataset.epEvents || 0));
                    break;
                case 'copy-text':
                    copyToClipboard(btn.dataset.copyText || '', btn);
                    break;
                case 'copy-el-text':
                    copyToClipboard(document.getElementById(btn.dataset.targetId)?.textContent || '', btn);
                    break;
                case 'copy-el-value':
                    copyToClipboard(document.getElementById(btn.dataset.targetId)?.value || '', btn);
                    break;
                case 'open-create-key':
                    openCreateKeyModal();
                    break;
                case 'close-create-key':
                    closeCreateKeyModal();
                    break;
                case 'submit-create-key':
                    submitCreateKey();
                    break;
                case 'finish-key-creation':
                    finishKeyCreation();
                    break;
                case 'revoke-api-key':
                    revokeApiKey(btn.dataset.keyId);
                    break;
                case 'run-retention-sweep':
                    triggerRetentionSweep(document.getElementById('retention-ep-select')?.value || '');
                    break;
                case 'init-2fa':
                    initiateTwoFactorSetup();
                    break;
                case 'copy-2fa-backup':
                    copyTwoFactorBackupCodes(btn);
                    break;
                case 'print-2fa-backup':
                    printTwoFactorBackupCodes();
                    break;
                case 'link-oauth':
                    linkOAuthProvider(btn.dataset.provider, btn);
                    break;
                case 'unlink-oauth':
                    unlinkOAuthProvider(btn.dataset.provider);
                    break;
                case 'revoke-other-sessions':
                    revokeOtherSessions();
                    break;
                case 'close-dialog':
                    closeDialogEl(document.getElementById(btn.dataset.dialogId));
                    break;
                case 'close-delete-ep':
                    closeDeleteEndpointModal();
                    break;
                case 'confirm-delete-ep':
                    confirmDeleteEndpoint();
                    break;
                case 'open-delete-account':
                    openDeleteAccountModal();
                    break;
                case 'confirm-delete-account':
                    confirmDeleteAccount();
                    break;
                case 'close-add-dest':
                    closeAddDestinationModal();
                    break;
                case 'close-transform':
                    closeTransformModal();
                    break;
                case 'test-transform':
                    testTransformRules();
                    break;
                case 'load-latest-sample':
                    loadLatestEventSample();
                    break;
                case 'save-transform':
                    saveTransformRules();
                    break;
                case 'close-schema':
                    closeSchemaModal();
                    break;
                case 'reset-schema':
                    resetSchemaBaseline();
                    break;
            }
        });
    });

    async function pollEndpointTelemetry() {
        if (document.hidden) return;
        const cards = Array.from(document.querySelectorAll('[data-endpoint-card]'));
        if (!cards.length) return;
        // One batched request replaces the per-card 2-fetch fan-out
        // (CA-01/CA-02). Destination detail stays on the per-endpoint routes.
        try {
            const res = await fetch('/api/endpoints/telemetry');
            if (!res.ok) return;
            const data = await res.json();
            const telemetry = (data && data.endpoints) || {};
            for (const card of cards) {
                const epId = card.dataset.endpointCard;
                const entry = epId ? telemetry[epId] : null;
                if (!entry) continue;
                const pt = (entry.circuit && entry.circuit.primary_target) || {};
                const cbBadge = document.getElementById(`circuit-badge-${epId}`);
                const flapBadge = document.getElementById(`flapping-badge-${epId}`);
                if (cbBadge) {
                    if (pt.state === 'open') {
                        const secs = Math.round(pt.cooldown_remaining_sec || 0);
                        const fmtSecs = window.DeadHookI18n ? window.DeadHookI18n.formatNumber(secs) : String(secs);
                        cbBadge.className = 'dh-badge dh-badge--crimson';
                        cbBadge.textContent = _epT('client_app.endpoints.circuit_open', { seconds: fmtSecs }, `CIRCUIT: OPEN (${secs}s)`);
                        // The SSR [RESET CIRCUIT] button only exists when the
                        // circuit was already open at render time. Inject one
                        // when the circuit trips while the page is open.
                        ensureResetCircuitButton(epId);
                    } else if (pt.state === 'half_open') {
                        cbBadge.className = 'dh-badge dh-badge--amber';
                        cbBadge.textContent = _epT('client_app.endpoints.circuit_probing', null, 'CIRCUIT: PROBING');
                        removeResetCircuitButton(epId);
                    } else {
                        cbBadge.className = 'dh-badge dh-badge--cyan';
                        cbBadge.textContent = _epT('client_app.endpoints.circuit_closed', null, 'CIRCUIT: CLOSED');
                        removeResetCircuitButton(epId);
                    }
                }
                if (flapBadge) {
                    flapBadge.hidden = pt.is_flapping !== true;
                }
                const slaStats = (entry.latency && entry.latency.primary_target) || {};
                const slaEl = document.getElementById(`latency-sla-${epId}`);
                if (slaEl) {
                    const p50Raw = Number(slaStats.p50_ms || 0);
                    const p95Raw = Number(slaStats.p95_ms || 0);
                    const p50 = window.DeadHookI18n ? window.DeadHookI18n.formatNumber(Math.round(p50Raw)) : p50Raw.toFixed(0);
                    const p95 = window.DeadHookI18n ? window.DeadHookI18n.formatNumber(Math.round(p95Raw)) : p95Raw.toFixed(0);
                    const st = String(slaStats.state || 'insufficient_data').toLowerCase();
                    if (st === 'breaching') {
                        slaEl.className = 'dh-badge dh-badge--amber dh-badge--wrap tabular-nums';
                        slaEl.textContent = _epT('client_app.endpoints.sla_breaching', { p50, p95 }, `SLA BREACHING: P50 ${p50} / P95 ${p95} MS`);
                    } else if (st === 'healthy') {
                        slaEl.className = 'dh-badge dh-badge--cyan dh-badge--wrap tabular-nums';
                        slaEl.textContent = _epT('client_app.endpoints.sla_nominal', { p50, p95 }, `SLA NOMINAL: P50 ${p50} / P95 ${p95} MS`);
                    } else {
                        slaEl.className = 'dh-badge dh-badge--muted dh-badge--wrap tabular-nums';
                        slaEl.textContent = _epT('client_app.endpoints.sla_no_samples', null, 'SLA: NO SAMPLES');
                    }
                }
            }
        } catch (e) { /* Ignore transient polling errors. */ }
    }

    function removeResetCircuitButton(epId) {
        const badge = document.getElementById(`circuit-badge-${epId}`);
        const existing = badge?.parentElement?.querySelector(`[data-action="reset-circuit"][data-ep-id="${epId}"]`);
        if (existing) existing.remove();
    }

    function ensureResetCircuitButton(epId) {
        // Mirror the SSR markup at endpoints.html: the [RESET CIRCUIT] button
        // sits next to the circuit badge in the same flex row.
        const badge = document.getElementById(`circuit-badge-${epId}`);
        if (!badge || !badge.parentElement) return;
        if (badge.parentElement.querySelector(`[data-action="reset-circuit"][data-ep-id="${epId}"]`)) return;
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.setAttribute('data-action', 'reset-circuit');
        btn.setAttribute('data-ep-id', epId);
        btn.className = 'dh-btn-crimson dh-btn-micro dh-touch';
        btn.textContent = _epT('client_app.endpoints.circuit_reset_btn', null, '[RESET CIRCUIT]');
        badge.parentElement.appendChild(btn);
    }

    async function validateMtlsInputs(certId, keyId, caId, resultId) {
        const certPem = (document.getElementById(certId)?.value || '').trim();
        const keyPem = (document.getElementById(keyId)?.value || '').trim();
        const caPem = (document.getElementById(caId)?.value || '').trim() || null;
        const outEl = document.getElementById(resultId);
        if (!outEl) return;

        if (!certPem || !keyPem) {
            outEl.innerHTML = `<span class="dh-badge dh-badge--crimson dh-alert-banner">${escapeHtml(_epT('client_app.endpoints.mtls_missing', null, '[ENTER CERTIFICATE AND PRIVATE KEY PEM]'))}</span>`;
            return;
        }
        outEl.innerHTML = `<span class="dh-badge dh-badge--muted">${escapeHtml(_epT('client_app.endpoints.mtls_validating', null, '[VALIDATING X.509...]'))}</span>`;

        try {
            const res = await fetch('/api/mtls/validate', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    certificate_pem: certPem,
                    private_key_pem: keyPem,
                    ca_cert_pem: caPem,
                }),
            });
            if (res.ok) {
                const data = await res.json().catch(() => ({}));
                if (data.valid) {
                    outEl.innerHTML = `<span class="dh-badge dh-badge--cyan">${escapeHtml(_epT('client_app.endpoints.mtls_valid', null, '[VALID X.509 KEYPAIR]'))}</span>`;
                } else {
                    const errText = extractErrorMessage(data, _epT('client_app.endpoints.mtls_failed', null, 'Validation failed'));
                    outEl.innerHTML = `<span class="dh-badge dh-badge--crimson dh-alert-banner">${escapeHtml(errText)}</span>`;
                }
            } else {
                const errText = await readApiError(res, _epT('client_app.endpoints.mtls_failed', null, 'Validation failed'));
                outEl.innerHTML = `<span class="dh-badge dh-badge--crimson dh-alert-banner">${escapeHtml(errText)}</span>`;
            }
        } catch (err) {
            outEl.innerHTML = `<span class="dh-badge dh-badge--crimson dh-alert-banner">${escapeHtml(_epT('client_app.endpoints.mtls_network_error', null, '[NETWORK ERROR VALIDATING MTLS]'))}</span>`;
        }
    }

    async function rotateSigningSecret(epId, epName) {
        const ok = await DeadHookHud.confirmModal({
            title: _epT('client_app.endpoints.rotate_title', null, 'ROTATE SIGNING SECRET'),
            message: _epT('client_app.endpoints.rotate_msg', { name: epName }, `Rotate the outbound X-DeadHook-Signature HMAC secret for "${epName}"? Downstream verifiers must update to the new secret immediately.`),
            confirmLabel: _epT('client_app.endpoints.rotate_confirm', null, 'ROTATE SECRET'),
            cancelLabel: _epT('client_app.dashboard.confirm_abort', null, 'ABORT'),
            tone: 'amber',
        });
        if (!ok) return;

        try {
            const res = await fetch(`/api/endpoints/${encodeURIComponent(epId)}/rotate-signing-secret`, {
                method: 'POST',
            });
            if (!res.ok) {
                showToast(await readApiError(res, _epT('client_app.endpoints.rotate_failed', null, 'Failed to rotate signing secret')), 'error');
                return;
            }
            const data = await res.json().catch(() => ({}));
            const nameEl = document.getElementById('rotated-ep-name');
            const valEl = document.getElementById('rotated-signing-secret-val');
            if (nameEl) nameEl.textContent = epName;
            if (valEl) {
                valEl.value = '';
                valEl.removeAttribute('value');
                valEl.value = data.signing_secret || '';
            }
            openDialogEl(document.getElementById('signing-secret-modal'));
            if (valEl) {
                valEl.focus();
                valEl.select();
            }
            showToast(_epT('client_app.endpoints.rotate_success', null, 'Signing secret rotated'));
        } catch (err) {
            showToast(_epT('client_app.endpoints.rotate_network_error', null, 'Network error rotating signing secret'), 'error');
        }
    }

    let pendingTwoFactorSetup = { secret: '', backupCodes: [] };

    async function initiateTwoFactorSetup() {
        const btn = document.getElementById('twofa-init-btn');
        if (btn) btn.disabled = true;
        try {
            const res = await fetch('/api/auth/2fa/setup', { method: 'POST' });
            if (!res.ok) {
                showToast(await readApiError(res, _epT('client_app.endpoints.twofa_init_failed', null, 'Failed to initiate 2FA setup')), 'error');
                return;
            }
            const data = await res.json().catch(() => ({}));
            pendingTwoFactorSetup = {
                secret: data.secret || '',
                backupCodes: Array.isArray(data.backup_codes) ? data.backup_codes : [],
            };
            const secEl = document.getElementById('twofa-secret-display');
            const uriEl = document.getElementById('twofa-uri-display');
            const codesEl = document.getElementById('twofa-backup-codes');
            const stageEl = document.getElementById('twofa-setup-stage');
            if (secEl) secEl.value = pendingTwoFactorSetup.secret;
            if (uriEl) uriEl.value = data.otpauth_uri || '';
            if (codesEl) {
                codesEl.replaceChildren();
                pendingTwoFactorSetup.backupCodes.forEach((code) => {
                    const chip = document.createElement('div');
                    chip.className = 'px-2.5 py-1.5 border border-white/15 bg-black/70 text-center';
                    chip.textContent = code;
                    codesEl.appendChild(chip);
                });
            }
            if (stageEl) stageEl.hidden = false;
        } catch (err) {
            showToast(_epT('client_app.endpoints.twofa_init_network_error', null, 'Network error starting 2FA setup'), 'error');
        } finally {
            if (btn) btn.disabled = false;
        }
    }

    function copyTwoFactorBackupCodes(btn = null) {
        if (!pendingTwoFactorSetup.backupCodes.length) return;
        copyToClipboard(pendingTwoFactorSetup.backupCodes.join('\n'), btn);
    }

    function printTwoFactorBackupCodes() {
        if (!pendingTwoFactorSetup.backupCodes.length) return;
        window.print();
    }

    let twofaEnableInFlight = false;
    async function submitEnableTwoFactor(e) {
        e.preventDefault();
        if (twofaEnableInFlight) return;
        twofaEnableInFlight = true;
        const submitBtn = document.getElementById('twofa-enable-btn');
        if (submitBtn) submitBtn.disabled = true;
        const code = (document.getElementById('twofa-enable-code')?.value || '').trim();
        const pwEl = document.getElementById('twofa-enable-password');
        const password = pwEl ? pwEl.value : null;
        try {
            const res = await fetch('/api/auth/2fa/enable', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    secret: pendingTwoFactorSetup.secret || null,
                    code,
                    password,
                    backup_codes: pendingTwoFactorSetup.backupCodes,
                }),
            });
            if (res.ok) {
                const data = await res.json().catch(() => ({}));
                reloadWithToast(data.message || _epT('client_app.endpoints.twofa_enable_success', null, 'Two-factor authentication enabled'));
            } else {
                showToast(await readApiError(res, _epT('client_app.endpoints.twofa_enable_failed', null, 'Failed to enable 2FA')), 'error');
            }
        } catch (err) {
            showToast(_epT('client_app.endpoints.twofa_enable_network_error', null, 'Network error activating 2FA'), 'error');
        } finally {
            twofaEnableInFlight = false;
            if (submitBtn) submitBtn.disabled = false;
        }
    }

    let twofaDisableInFlight = false;
    async function submitDisableTwoFactor(e) {
        e.preventDefault();
        if (twofaDisableInFlight) return;
        const ok = await DeadHookHud.confirmModal({
            title: _epT('client_app.endpoints.twofa_disable_title', null, 'DISABLE TWO-FACTOR AUTH'),
            message: _epT('client_app.endpoints.twofa_disable_msg', null, 'Disable TOTP two-factor authentication on your operator account?'),
            confirmLabel: _epT('client_app.endpoints.twofa_disable_confirm', null, 'DISABLE 2FA'),
            cancelLabel: _epT('client_app.dashboard.confirm_abort', null, 'KEEP ENABLED'),
            tone: 'crimson',
        });
        if (!ok) return;

        twofaDisableInFlight = true;
        const submitBtn = document.getElementById('twofa-disable-btn');
        if (submitBtn) submitBtn.disabled = true;
        const pwEl = document.getElementById('twofa-disable-password');
        const password = pwEl ? pwEl.value : 'oauth-verified';
        const code = (document.getElementById('twofa-disable-code')?.value || '').trim();

        try {
            const res = await fetch('/api/auth/2fa/disable', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ password, code }),
            });
            if (res.ok) {
                const data = await res.json().catch(() => ({}));
                reloadWithToast(data.message || _epT('client_app.endpoints.twofa_disable_success', null, 'Two-factor authentication disabled'));
            } else {
                showToast(await readApiError(res, _epT('client_app.endpoints.twofa_disable_failed', null, 'Failed to disable 2FA')), 'error');
            }
        } catch (err) {
            showToast(_epT('client_app.endpoints.twofa_disable_network_error', null, 'Network error disabling 2FA'), 'error');
        } finally {
            twofaDisableInFlight = false;
            if (submitBtn) submitBtn.disabled = false;
        }
    }

    let oauthLinkInFlight = false;
    async function linkOAuthProvider(provider, triggerBtn = null) {
        if (!provider || oauthLinkInFlight) return;
        const normalized = String(provider).trim().toLowerCase();
        if (normalized !== 'github' && normalized !== 'google') return;
        oauthLinkInFlight = true;
        if (triggerBtn) triggerBtn.disabled = true;
        try {
            const res = await fetch(`/auth/oauth/${encodeURIComponent(normalized)}/link`, {
                method: 'POST',
                headers: { 'X-Requested-With': 'XMLHttpRequest' },
            });
            if (res.ok) {
                const data = await res.json().catch(() => ({}));
                if (typeof data.authorization_url === 'string' && /^https?:\/\//i.test(data.authorization_url)) {
                    window.location.href = data.authorization_url;
                    return;
                }
                showToast(_epT('client_app.endpoints.oauth_link_failed', null, 'Failed to start OAuth linking'), 'error');
            } else {
                showToast(await readApiError(res, _epT('client_app.endpoints.oauth_link_failed', null, 'Failed to start OAuth linking')), 'error');
            }
        } catch (err) {
            showToast(_epT('client_app.endpoints.oauth_link_network_error', null, 'Network error starting OAuth linking'), 'error');
        } finally {
            oauthLinkInFlight = false;
            if (triggerBtn) triggerBtn.disabled = false;
        }
    }

    async function unlinkOAuthProvider(provider) {
        if (!provider) return;
        const ok = await DeadHookHud.confirmModal({
            title: _epT('client_app.endpoints.oauth_unlink_title', null, 'UNLINK OAUTH PROVIDER'),
            message: _epT('client_app.endpoints.oauth_unlink_msg', { provider: provider.toUpperCase() }, `Unlink ${provider.toUpperCase()} from your DeadHook account?`),
            confirmLabel: _epT('client_app.endpoints.oauth_unlink_confirm', null, 'UNLINK'),
            cancelLabel: _epT('client_app.endpoints.oauth_unlink_cancel', null, 'CANCEL'),
            tone: 'crimson',
        });
        if (!ok) return;

        try {
            const res = await fetch(`/api/auth/oauth/${encodeURIComponent(provider)}/unlink`, {
                method: 'POST',
            });
            if (res.ok) {
                const data = await res.json().catch(() => ({}));
                reloadWithToast(data.message || _epT('client_app.endpoints.oauth_unlink_success', { provider }, `${provider} account unlinked`));
            } else {
                showToast(await readApiError(res, _epT('client_app.endpoints.oauth_unlink_failed', null, 'Failed to unlink provider')), 'error');
            }
        } catch (err) {
            showToast(_epT('client_app.endpoints.oauth_unlink_network_error', null, 'Network error unlinking provider'), 'error');
        }
    }

    async function revokeOtherSessions() {
        const ok = await DeadHookHud.confirmModal({
            title: _epT('client_app.endpoints.sessions_revoke_title', null, 'SIGN OUT OTHER SESSIONS'),
            message: _epT('client_app.endpoints.sessions_revoke_msg', null, 'Invalidate all other browser sessions and active WebSockets? This browser stays signed in with a new session cookie.'),
            confirmLabel: _epT('client_app.endpoints.sessions_revoke_confirm', null, 'SIGN OUT OTHERS'),
            cancelLabel: _epT('client_app.dashboard.confirm_abort', null, 'ABORT'),
            tone: 'amber',
        });
        if (!ok) return;

        try {
            const res = await fetch('/api/auth/sessions/revoke-all', {
                method: 'POST',
            });
            if (res.ok) {
                const data = await res.json().catch(() => ({}));
                showToast(data.message || _epT('client_app.endpoints.sessions_revoke_success', null, 'All other active sessions have been signed out.'));
            } else {
                showToast(await readApiError(res, _epT('client_app.endpoints.sessions_revoke_failed', null, 'Failed to revoke sessions')), 'error');
            }
        } catch (err) {
            showToast(_epT('client_app.endpoints.sessions_revoke_network_error', null, 'Network error revoking sessions'), 'error');
        }
    }

    function updateCliCommand(epId, slug, baseUrl, targetUrl) {
        const codeEl = document.getElementById(`cli-cmd-${epId}`);
        if (!codeEl) return;
        const cleanTarget = (targetUrl || '').trim() || 'http://localhost:3000/webhook';
        codeEl.textContent = `deadhook listen -e ${slug} -f ${cleanTarget} -s ${baseUrl} -k <YOUR_API_KEY>`;
    }

    async function loadApiKeys() {
        const container = document.getElementById('api-keys-container');
        if (!container) return;
        // The initial rows are server-rendered; skip the startup XHR once
        // and fetch normally on later calls (create/revoke refreshes).
        if (container.dataset.ssrHydrated === 'true') {
            container.dataset.ssrHydrated = 'false';
            return;
        }
        try {
            const res = await fetch('/api/keys');
            if (res.status === 401) {
                container.innerHTML = `<div class="p-8 text-center font-mono text-xs text-slate-400">${escapeHtml(_epT('client_app.endpoints.keys_login_required', null, 'Log in to manage developer API keys.'))}</div>`;
                return;
            }
            const keys = await res.json();
            if (!keys.length) {
                container.innerHTML = `<div class="p-8 text-center font-mono text-xs text-slate-400">${escapeHtml(_epT('client_app.endpoints.keys_empty', null, 'No API keys created yet. Generate one above to access the DeadHook REST API.'))}</div>`;
                return;
            }

            container.innerHTML = keys.map((k) => {
                const statusCls = k.is_active ? 'dh-badge--cyan' : 'dh-badge--crimson';
                const statusLabel = k.is_active
                    ? _epT('client_app.endpoints.keys_status_active', null, 'ACTIVE')
                    : _epT('client_app.endpoints.keys_status_revoked', null, 'REVOKED');
                const lastUsedFormatted = k.last_used_at ? _epFormatDate(k.last_used_at, { timeStyle: 'short' }) : '';
                const lastUsedText = k.last_used_at
                    ? _epT('client_app.endpoints.keys_last_used', { time: lastUsedFormatted }, ` // Last used: ${lastUsedFormatted}`)
                    : _epT('client_app.endpoints.keys_never_used', null, ' // Never used');
                const createdDate = _epFormatDate(k.created_at, { dateStyle: 'medium' });
                const createdTime = _epFormatDate(k.created_at, { timeStyle: 'short' });
                const createdText = _epT('client_app.endpoints.keys_created', { date: createdDate, time: createdTime }, `Created: ${createdDate} ${createdTime}`);
                const revokeLabel = _epT('client_app.endpoints.keys_btn_revoke', null, '[REVOKE]');
                return `
                <div class="p-5 flex flex-col sm:flex-row sm:items-center justify-between gap-4">
                    <div>
                        <div class="flex items-center gap-2 flex-wrap">
                            <span class="text-sm font-bold text-white">${escapeHtml(k.name)}</span>
                            <span class="dh-badge dh-badge--violet">${escapeHtml(k.key_prefix)}</span>
                            <span class="dh-badge ${statusCls}">
                                ${escapeHtml(statusLabel)}
                            </span>
                        </div>
                        <div class="font-mono text-xs text-slate-400 mt-1">
                            ${escapeHtml(createdText)}${escapeHtml(lastUsedText)}
                        </div>
                    </div>
                    <div>
                        <button type="button" data-action="revoke-api-key" data-key-id="${encodeURIComponent(k.id)}" class="dh-btn-crimson dh-btn-micro dh-touch">
                            ${escapeHtml(revokeLabel)}
                        </button>
                    </div>
                </div>`;
            }).join('');
        } catch (err) {
            container.innerHTML = `<div class="p-8 text-center font-mono text-xs text-rose-400">${escapeHtml(_epT('client_app.endpoints.keys_load_failed', null, 'Failed to load API keys.'))}</div>`;
        }
    }

    function clearKeyModalSecrets() {
        const revealedInput = document.getElementById('revealed-secret-key');
        if (revealedInput) {
            revealedInput.value = '';
            revealedInput.removeAttribute('value');
        }
        const nameInput = document.getElementById('new-key-name');
        if (nameInput) nameInput.value = '';
        hideKeyModalError();
    }

    // Inline failure message inside the top-layer key modal. A page-level
    // toast renders underneath an open dialog, so keep the error attached.
    function showKeyModalError(message) {
        const el = document.getElementById('key-modal-error');
        if (!el) {
            showToast(message, 'error');
            return;
        }
        el.textContent = message;
        el.hidden = false;
    }

    function hideKeyModalError() {
        const el = document.getElementById('key-modal-error');
        if (el) {
            el.textContent = '';
            el.hidden = true;
        }
    }

    function openCreateKeyModal() {
        clearKeyModalSecrets();
        document.getElementById('key-create-form-view').classList.remove('hidden');
        document.getElementById('key-revealed-view').classList.add('hidden');
        openDialogEl(document.getElementById('key-modal'));
    }

    function closeCreateKeyModal() {
        clearKeyModalSecrets();
        closeDialogEl(document.getElementById('key-modal'));
    }

    let createKeyInFlight = false;

    async function submitCreateKey() {
        // A rapid double click would create two live API keys; the loser key
        // is orphaned with a secret that was never shown. Serialize requests.
        if (createKeyInFlight) return;
        const name = document.getElementById('new-key-name').value.trim();
        if (!name) {
            showKeyModalError(_epT('client_app.endpoints.keys_name_required', null, 'Please provide a name for the key'));
            document.getElementById('new-key-name')?.focus();
            return;
        }
        createKeyInFlight = true;
        const btn = document.getElementById('key-create-submit-btn') || document.querySelector('[data-action="submit-create-key"]');
        if (btn) btn.disabled = true;
        try {
            const res = await fetch('/api/keys', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ name }),
            });
            if (res.ok) {
                const data = await res.json();
                document.getElementById('key-create-form-view').classList.add('hidden');
                document.getElementById('revealed-secret-key').value = data.secret_key;
                document.getElementById('key-revealed-view').classList.remove('hidden');
                const revealedInput = document.getElementById('revealed-secret-key');
                if (revealedInput) {
                    revealedInput.focus();
                    revealedInput.select();
                }
                loadApiKeys();
            } else {
                showKeyModalError(await readApiError(res, _epT('client_app.endpoints.keys_create_failed', null, 'Error generating key')));
            }
        } catch (err) {
            showKeyModalError(_epT('client_app.endpoints.keys_create_network_error', null, 'Network error generating API key'));
        } finally {
            createKeyInFlight = false;
            if (btn) btn.disabled = false;
        }
    }

    function finishKeyCreation() {
        closeCreateKeyModal();
        loadApiKeys();
    }

    async function revokeApiKey(keyId) {
        const ok = await DeadHookHud.confirmModal({
            title: _epT('client_app.endpoints.keys_revoke_title', null, 'REVOKE API KEY'),
            message: _epT('client_app.endpoints.keys_revoke_msg', null, 'Revoke this API key? Any service or CLI tunnel using it will be blocked immediately.'),
            confirmLabel: _epT('client_app.endpoints.keys_revoke_confirm', null, 'REVOKE KEY'),
            cancelLabel: _epT('client_app.dashboard.confirm_abort', null, 'ABORT'),
            tone: 'crimson',
        });
        if (!ok) return;
        try {
            const res = await fetch(`/api/keys/${keyId}`, { method: 'DELETE' });
            if (res.ok) {
                showToast(_epT('client_app.endpoints.keys_revoke_success', null, 'API key revoked'));
                loadApiKeys();
            } else {
                showToast(await readApiError(res, _epT('client_app.endpoints.keys_revoke_failed', null, 'Failed to revoke API key')), 'error');
            }
        } catch (err) {
            showToast(_epT('client_app.endpoints.keys_revoke_network_error', null, 'Network error revoking API key'), 'error');
        }
    }

    function showFieldError(fieldId, message) {
        const field = document.getElementById(fieldId);
        const errEl = document.getElementById(`${fieldId}-err`);
        const detailsEl = field ? field.closest('details') : null;
        if (detailsEl) detailsEl.open = true;
        if (field) {
            field.setAttribute('aria-invalid', 'true');
            field.focus();
        }
        if (errEl) {
            errEl.textContent = message;
            errEl.classList.remove('hidden');
        }
    }

    function clearFieldError(fieldId) {
        const field = document.getElementById(fieldId);
        const errEl = document.getElementById(`${fieldId}-err`);
        if (field) {
            field.removeAttribute('aria-invalid');
        }
        if (errEl) {
            errEl.textContent = '';
            errEl.classList.add('hidden');
        }
    }

    async function handleCreateEndpoint(e) {
        e.preventDefault();
        clearFieldError('ep-custom-headers');
        clearFieldError('ep-transform-rules');

        const epName = document.getElementById('ep-name').value.trim();
        const epSlug = document.getElementById('ep-slug').value.trim();
        const epTarget = document.getElementById('ep-target').value.trim();
        if (!epName) {
            showToast(_epT('client_app.endpoints.ep_name_blank', null, 'Endpoint name cannot be blank'), 'error');
            document.getElementById('ep-name')?.focus();
            return;
        }

        const payload = {
            name: epName,
            slug: epSlug,
            target_url: epTarget,
            provider: document.getElementById('ep-provider').value,
            max_retries: parseInt(document.getElementById('ep-retries').value, 10),
            timeout_sec: parseFloat(document.getElementById('ep-timeout').value),
            rate_limit_per_minute: parseInt(document.getElementById('ep-rate-limit').value, 10) || 60,
            rate_limit_burst: parseInt(document.getElementById('ep-burst').value, 10) || 10,
            filter_events_include: document.getElementById('ep-filter-include').value.trim() || null,
            filter_events_exclude: document.getElementById('ep-filter-exclude').value.trim() || null,
            retention_days_delivered: parseInt(document.getElementById('ep-retention-delivered').value, 10) || null,
            retention_days_dead_letter: parseInt(document.getElementById('ep-retention-dead-letter').value, 10) || null,
            archive_cold_storage: document.getElementById('ep-archive-storage').checked,
        };

        const providerSecret = document.getElementById('ep-provider-secret')?.value.trim();
        if (providerSecret) payload.provider_secret = providerSecret;

        const egressProxy = document.getElementById('ep-egress-proxy')?.value.trim();
        if (egressProxy) payload.egress_proxy_url = egressProxy;

        const customHeadersRaw = document.getElementById('ep-custom-headers').value.trim();
        if (customHeadersRaw) {
            try {
                const parsedHeaders = JSON.parse(customHeadersRaw);
                if (!parsedHeaders || typeof parsedHeaders !== 'object' || Array.isArray(parsedHeaders)) {
                    showFieldError('ep-custom-headers', _epT('client_app.endpoints.err_headers_object', null, 'Custom headers must be a JSON object of key-value pairs.'));
                    return;
                }
                payload.custom_headers = parsedHeaders;
            } catch (err) {
                showFieldError('ep-custom-headers', _epT('client_app.endpoints.err_headers_json', { error: err.message }, `Invalid JSON in Custom Headers: ${err.message}`));
                return;
            }
        }

        const transformRulesRaw = document.getElementById('ep-transform-rules').value.trim();
        if (transformRulesRaw) {
            try {
                const parsedRules = JSON.parse(transformRulesRaw);
                if (!Array.isArray(parsedRules)) {
                    showFieldError('ep-transform-rules', _epT('client_app.endpoints.err_transforms_array', null, 'Transformation rules must be a JSON array of rule objects.'));
                    return;
                }
                payload.transformation_rules = parsedRules;
            } catch (err) {
                showFieldError('ep-transform-rules', _epT('client_app.endpoints.err_transforms_json', { error: err.message }, `Invalid JSON in Transformation Rules: ${err.message}`));
                return;
            }
        }

        const mtlsEnabled = document.getElementById('ep-mtls-enabled')?.checked || false;
        if (mtlsEnabled) {
            payload.mtls_enabled = true;
            payload.mtls_certificate_pem = document.getElementById('ep-mtls-cert')?.value.trim() || null;
            payload.mtls_private_key = document.getElementById('ep-mtls-key')?.value.trim() || null;
            payload.mtls_ca_cert_pem = document.getElementById('ep-mtls-ca')?.value.trim() || null;
        }

        const dedupEnabled = document.getElementById('ep-dedup-enabled')?.checked || false;
        if (dedupEnabled) {
            payload.deduplication_enabled = true;
            payload.deduplication_window_sec = parseInt(document.getElementById('ep-dedup-window')?.value, 10) || 300;
            payload.deduplication_header = document.getElementById('ep-dedup-header')?.value.trim() || null;
            payload.deduplication_json_path = document.getElementById('ep-dedup-json-path')?.value.trim() || null;
            payload.deduplication_use_payload_hash = document.getElementById('ep-dedup-payload-hash')?.checked || false;
        }

        // Disable the submit button while in flight: a rapid double click
        // submits twice and races on the endpoint slug.
        const submitBtn = e.submitter || document.querySelector('#create-endpoint-form button[type="submit"]');
        if (submitBtn) submitBtn.disabled = true;
        try {
            const res = await fetch('/api/endpoints', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload),
            });
            if (res.ok) {
                reloadWithToast(_epT('client_app.endpoints.ep_create_success', null, 'Endpoint created successfully!'));
            } else {
                showToast(await readApiError(res, _epT('client_app.endpoints.ep_create_failed', null, 'Error creating endpoint')), 'error');
            }
        } catch (err) {
            showToast(_epT('client_app.endpoints.ep_create_network_error', null, 'Network error creating endpoint'), 'error');
        } finally {
            if (submitBtn) submitBtn.disabled = false;
        }
    }

    let pendingDeleteEndpoint = { id: null, slug: '' };

    function openDeleteEndpointModal(epId, epName, epSlug, eventCount) {
        pendingDeleteEndpoint = { id: epId, slug: epSlug };
        document.getElementById('delete-ep-name').textContent = epName;
        document.getElementById('delete-ep-slug-code').textContent = `/wh/${epSlug}`;
        document.getElementById('delete-ep-slug-prompt').textContent = epSlug;
        document.getElementById('delete-ep-count').textContent = window.DeadHookI18n
            ? window.DeadHookI18n.formatNumber(eventCount || 0)
            : String(eventCount || 0);
        const input = document.getElementById('delete-ep-confirm-input');
        const btn = document.getElementById('delete-ep-confirm-btn');
        if (input) input.value = '';
        if (btn) btn.disabled = true;
        openDialogEl(document.getElementById('delete-ep-modal'));
    }

    function closeDeleteEndpointModal() {
        closeDialogEl(document.getElementById('delete-ep-modal'));
    }

    async function confirmDeleteEndpoint() {
        if (!pendingDeleteEndpoint.id) return;
        const epId = pendingDeleteEndpoint.id;
        closeDeleteEndpointModal();
        try {
            const res = await fetch(`/api/endpoints/${epId}`, { method: 'DELETE' });
            if (res.ok) {
                reloadWithToast(_epT('client_app.endpoints.ep_delete_success', null, 'Endpoint deleted'));
            } else {
                showToast(await readApiError(res, _epT('client_app.endpoints.ep_delete_failed', null, 'Failed to delete endpoint')), 'error');
            }
        } catch (err) {
            showToast(_epT('client_app.endpoints.ep_delete_network_error', null, 'Network error deleting endpoint'), 'error');
        }
    }

    function clearDeleteAccountInputs() {
        ['delete-account-email', 'delete-account-password', 'delete-account-totp'].forEach((id) => {
            const el = document.getElementById(id);
            if (el) el.value = '';
        });
    }

    function openDeleteAccountModal() {
        clearDeleteAccountInputs();
        openDialogEl(document.getElementById('delete-account-modal'));
        document.getElementById('delete-account-email')?.focus();
    }

    // Inline failure message inside the destructive modal. A page-level toast
    // detaches the error from the dialog context; keep it where the action is.
    function showDeleteAccountError(message) {
        const el = document.getElementById('delete-account-error');
        if (!el) {
            showToast(message, 'error');
            return;
        }
        el.textContent = message;
        el.hidden = false;
    }

    async function confirmDeleteAccount() {
        const confirmEmail = (document.getElementById('delete-account-email')?.value || '').trim();
        if (!confirmEmail) {
            showDeleteAccountError(_epT('client_app.endpoints.acct_email_required', null, 'Enter your account email to confirm deletion'));
            document.getElementById('delete-account-email')?.focus();
            return;
        }
        const passwordEl = document.getElementById('delete-account-password');
        const totpEl = document.getElementById('delete-account-totp');
        const payload = { confirm_email: confirmEmail };
        if (passwordEl) {
            if (!passwordEl.value) {
                showDeleteAccountError(_epT('client_app.endpoints.acct_password_required', null, 'Enter your current password'));
                passwordEl.focus();
                return;
            }
            payload.password = passwordEl.value;
        }
        if (totpEl) {
            const totpCode = totpEl.value.trim();
            if (!totpCode) {
                showDeleteAccountError(_epT('client_app.endpoints.acct_totp_required', null, 'Enter your 2FA code or recovery PIN'));
                totpEl.focus();
                return;
            }
            payload.totp_code = totpCode;
        }

        const btn = document.getElementById('delete-account-confirm-btn');
        if (btn) btn.disabled = true;
        try {
            const res = await fetch('/api/auth/account', {
                method: 'DELETE',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload),
            });
            if (res.ok) {
                clearDeleteAccountInputs();
                try { sessionStorage.removeItem('dh_flash'); } catch (_) {}
                const homeUrl = (window.DeadHookI18n && typeof window.DeadHookI18n.getLocaleHomeUrl === 'function')
                    ? window.DeadHookI18n.getLocaleHomeUrl()
                    : '/';
                window.location.replace(homeUrl);
                return;
            }
            const message = await readApiError(res, _epT('client_app.endpoints.acct_delete_failed', null, 'Failed to delete account'));
            showToast(message, 'error');
            showDeleteAccountError(message);
        } catch (err) {
            showDeleteAccountError(_epT('client_app.endpoints.acct_delete_network_error', null, 'Network error deleting account'));
        } finally {
            if (btn) btn.disabled = false;
        }
    }

    let retentionSweepInFlight = false;

    async function triggerRetentionSweep(epId) {
        if (retentionSweepInFlight) return;
        const url = epId ? `/api/retention/sweep?endpoint_id=${encodeURIComponent(epId)}` : '/api/retention/sweep';
        retentionSweepInFlight = true;
        const btn = document.querySelector('[data-action="run-retention-sweep"]');
        if (btn) btn.disabled = true;
        try {
            showToast(_epT('client_app.endpoints.sweep_starting', null, 'Starting retention sweep...'));
            const res = await fetch(url, { method: 'POST' });
            if (res.ok) {
                const data = await res.json();
                reloadWithToast(data.message);
            } else {
                showToast(await readApiError(res, _epT('client_app.endpoints.sweep_failed', null, 'Sweep failed')), 'error');
            }
        } catch (err) {
            showToast(_epT('client_app.endpoints.sweep_network_error', null, 'Network error running retention sweep'), 'error');
        } finally {
            retentionSweepInFlight = false;
            if (btn) btn.disabled = false;
        }
    }

    // Inline failure message inside the top-layer destination modal. A
    // page-level toast renders underneath an open dialog.
    function showDestModalError(message) {
        const el = document.getElementById('dest-modal-error');
        if (!el) {
            showToast(message, 'error');
            return;
        }
        el.textContent = message;
        el.hidden = false;
    }

    function hideDestModalError() {
        const el = document.getElementById('dest-modal-error');
        if (el) {
            el.textContent = '';
            el.hidden = true;
        }
    }

    function openAddDestinationModal(epId, epName) {
        document.getElementById('dest-ep-id').value = epId;
        document.getElementById('dest-ep-name-display').textContent = epName;
        document.getElementById('dest-name').value = '';
        document.getElementById('dest-target-url').value = '';
        hideDestModalError();
        const mtlsChk = document.getElementById('dest-mtls-enabled');
        if (mtlsChk) mtlsChk.checked = false;
        ['dest-mtls-cert', 'dest-mtls-key', 'dest-mtls-ca'].forEach((id) => {
            const el = document.getElementById(id);
            if (el) el.value = '';
        });
        const valRes = document.getElementById('dest-mtls-validate-result');
        if (valRes) valRes.textContent = '';
        openDialogEl(document.getElementById('dest-modal'));
    }

    function closeAddDestinationModal() {
        closeDialogEl(document.getElementById('dest-modal'));
    }

    async function submitAddDestination(e) {
        e.preventDefault();
        const epId = document.getElementById('dest-ep-id').value;
        const name = document.getElementById('dest-name').value.trim();
        const targetUrl = document.getElementById('dest-target-url').value.trim();
        if (!name) {
            showDestModalError(_epT('client_app.endpoints.dest_name_blank', null, 'Target name cannot be blank'));
            document.getElementById('dest-name')?.focus();
            return;
        }
        if (!targetUrl) {
            showDestModalError(_epT('client_app.endpoints.dest_url_blank', null, 'Target URL cannot be blank'));
            document.getElementById('dest-target-url')?.focus();
            return;
        }

        const payload = { name, target_url: targetUrl };
        const mtlsEnabled = document.getElementById('dest-mtls-enabled')?.checked || false;
        if (mtlsEnabled) {
            payload.mtls_enabled = true;
            payload.mtls_certificate_pem = document.getElementById('dest-mtls-cert')?.value.trim() || null;
            payload.mtls_private_key = document.getElementById('dest-mtls-key')?.value.trim() || null;
            payload.mtls_ca_cert_pem = document.getElementById('dest-mtls-ca')?.value.trim() || null;
        }

        const submitBtn = e.submitter || document.querySelector('#dest-add-form button[type="submit"]');
        if (submitBtn) submitBtn.disabled = true;
        try {
            const res = await fetch(`/api/endpoints/${epId}/destinations`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload),
            });
            if (res.ok) {
                closeAddDestinationModal();
                reloadWithToast(_epT('client_app.endpoints.dest_add_success', null, 'Fan-out target added successfully!'));
            } else {
                showDestModalError(await readApiError(res, _epT('client_app.endpoints.dest_add_failed', null, 'Error adding target')));
            }
        } catch (err) {
            showDestModalError(_epT('client_app.endpoints.dest_add_network_error', null, 'Network error adding target'));
        } finally {
            if (submitBtn) submitBtn.disabled = false;
        }
    }


    (function () {
        const revealedIngestUrls = new Map();

        async function resolveSecretIngestUrl(epId) {
            if (revealedIngestUrls.has(epId)) {
                return revealedIngestUrls.get(epId);
            }
            const res = await fetch(`/api/endpoints/${encodeURIComponent(epId)}/ingest-url`, {
                cache: 'no-store',
            });
            if (!res.ok) {
                throw new Error(await readApiError(res, _epT('client_app.endpoints.ingest_url_load_failed', null, 'Failed to load ingest URL')));
            }
            const data = await res.json().catch(() => ({}));
            if (!data || !data.ingest_url) {
                throw new Error(_epT('client_app.endpoints.ingest_url_missing', null, 'Ingest URL missing in response'));
            }
            revealedIngestUrls.set(epId, data.ingest_url);
            return data.ingest_url;
        }

        document.addEventListener('DOMContentLoaded', () => {
            document.querySelectorAll('[data-secret-url-toggle]').forEach((btnEl) => {
                btnEl.addEventListener('click', async () => {
                    const epId = btnEl.getAttribute('data-secret-url-toggle');
                    const codeEl = document.getElementById(`secret-url-${epId}`);
                    if (!epId || !codeEl) return;

                    if (codeEl.dataset.revealed === 'true') {
                        codeEl.textContent = codeEl.dataset.masked || '';
                        codeEl.dataset.revealed = 'false';
                        btnEl.textContent = _epT('client_app.endpoints.btn_reveal', null, '[REVEAL]');
                        return;
                    }

                    btnEl.disabled = true;
                    try {
                        const fullUrl = await resolveSecretIngestUrl(epId);
                        codeEl.textContent = fullUrl;
                        codeEl.dataset.revealed = 'true';
                        btnEl.textContent = _epT('client_app.endpoints.btn_hide', null, '[HIDE]');
                    } catch (err) {
                        showToast(err?.message || _epT('client_app.endpoints.ingest_url_load_failed', null, 'Failed to load ingest URL'), 'error');
                    } finally {
                        btnEl.disabled = false;
                    }
                });
            });

            document.querySelectorAll('[data-secret-url-copy]').forEach((btnEl) => {
                btnEl.addEventListener('click', async () => {
                    const epId = btnEl.getAttribute('data-secret-url-copy');
                    if (!epId) return;
                    try {
                        if (revealedIngestUrls.has(epId)) {
                            await copyToClipboard(revealedIngestUrls.get(epId), btnEl);
                            return;
                        }
                        const urlPromise = resolveSecretIngestUrl(epId);
                        if (typeof ClipboardItem !== 'undefined' && navigator.clipboard && typeof navigator.clipboard.write === 'function') {
                            try {
                                await navigator.clipboard.write([
                                    new ClipboardItem({
                                        'text/plain': urlPromise.then((u) => new Blob([u], { type: 'text/plain' })),
                                    }),
                                ]);
                                showToast(_epT('client_public.core.copied', null, 'Copied to clipboard'));
                                if (btnEl.isConnected) {
                                    if (!btnEl.dataset.copyOrigText) btnEl.dataset.copyOrigText = btnEl.textContent || '';
                                    if (btnEl._copyTimer) window.clearTimeout(btnEl._copyTimer);
                                    const rect = btnEl.getBoundingClientRect();
                                    if (rect.width > 0) btnEl.style.minInlineSize = `${Math.ceil(rect.width)}px`;
                                    btnEl.textContent = _epT('client_public.core.btn_copied', null, '[COPIED]');
                                    btnEl.classList.remove('dh-copy-success');
                                    void btnEl.offsetWidth;
                                    btnEl.classList.add('dh-copy-success');
                                    btnEl._copyTimer = window.setTimeout(() => {
                                        btnEl.textContent = btnEl.dataset.copyOrigText || _epT('client_app.drawer.btn_copy', null, '[COPY]');
                                        btnEl.style.minInlineSize = '';
                                        btnEl.classList.remove('dh-copy-success');
                                        delete btnEl.dataset.copyOrigText;
                                        btnEl._copyTimer = null;
                                    }, 1200);
                                }
                                return;
                            } catch (_) {
                                // Fall back to writeText below using the already-started urlPromise.
                            }
                        }
                        const fullUrl = await urlPromise;
                        await copyToClipboard(fullUrl, btnEl);
                    } catch (err) {
                        showToast(err?.message || _epT('client_app.endpoints.ingest_url_copy_failed', null, 'Failed to copy ingest URL'), 'error');
                    }
                });
            });
        });
    })();

    async function toggleEndpoint(epId, epName, newActiveState) {
        // Pausing stops buffering; require confirmation like other destructive
        // toggles. Resuming reactivates the route directly.
        if (!newActiveState) {
            const ok = await DeadHookHud.confirmModal({
                title: _epT('client_app.endpoints.ep_pause_title', null, 'PAUSE ENDPOINT'),
                message: _epT('client_app.endpoints.ep_pause_msg', { name: epName }, `Pause "${epName}"? Inbound webhooks stop being buffered until you resume it.`),
                confirmLabel: _epT('client_app.endpoints.ep_pause_confirm', null, 'PAUSE ENDPOINT'),
                cancelLabel: _epT('client_app.dashboard.confirm_abort', null, 'ABORT'),
                tone: 'amber',
            });
            if (!ok) return;
        }
        try {
            const res = await fetch(`/api/endpoints/${encodeURIComponent(epId)}`, {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ is_active: Boolean(newActiveState) }),
            });
            if (res.ok) {
                reloadWithToast(newActiveState
                    ? _epT('client_app.endpoints.ep_resumed', null, 'Endpoint resumed')
                    : _epT('client_app.endpoints.ep_paused', null, 'Endpoint paused'));
            } else {
                showToast(await readApiError(res, _epT('client_app.endpoints.ep_update_failed', null, 'Failed to update endpoint')), 'error');
            }
        } catch (err) {
            showToast(_epT('client_app.endpoints.ep_update_network_error', null, 'Network error updating endpoint'), 'error');
        }
    }

    async function toggleDestination(epId, destId, newActiveState) {
        try {
            const res = await fetch(`/api/endpoints/${encodeURIComponent(epId)}/destinations/${encodeURIComponent(destId)}`, {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ is_active: Boolean(newActiveState) }),
            });
            if (res.ok) {
                reloadWithToast(newActiveState
                    ? _epT('client_app.endpoints.dest_resumed', null, 'Fan-out destination resumed')
                    : _epT('client_app.endpoints.dest_paused', null, 'Fan-out destination paused'));
            } else {
                showToast(await readApiError(res, _epT('client_app.endpoints.dest_update_failed', null, 'Failed to update destination')), 'error');
            }
        } catch (err) {
            showToast(_epT('client_app.endpoints.dest_update_network_error', null, 'Network error updating destination'), 'error');
        }
    }

    async function deleteDestination(epId, destId, destName) {
        const ok = await DeadHookHud.confirmModal({
            title: _epT('client_app.endpoints.dest_delete_title', null, 'REMOVE FAN-OUT TARGET'),
            message: _epT('client_app.endpoints.dest_delete_msg', { name: destName || destId }, `Remove fan-out destination "${destName || destId}" from this endpoint?`),
            confirmLabel: _epT('client_app.endpoints.dest_delete_confirm', null, 'REMOVE TARGET'),
            cancelLabel: _epT('client_app.dashboard.confirm_abort', null, 'ABORT'),
            tone: 'crimson',
        });
        if (!ok) return;
        try {
            const res = await fetch(`/api/endpoints/${encodeURIComponent(epId)}/destinations/${encodeURIComponent(destId)}`, {
                method: 'DELETE',
            });
            if (res.ok) {
                reloadWithToast(_epT('client_app.endpoints.dest_delete_success', null, 'Fan-out destination removed'));
            } else {
                showToast(await readApiError(res, _epT('client_app.endpoints.dest_delete_failed', null, 'Failed to remove destination')), 'error');
            }
        } catch (err) {
            showToast(_epT('client_app.endpoints.dest_delete_network_error', null, 'Network error removing destination'), 'error');
        }
    }

    async function resetCircuit(epId, destId = null) {
        let url = `/api/endpoints/${encodeURIComponent(epId)}/circuit/reset`;
        if (destId) url += `?destination_id=${encodeURIComponent(destId)}`;
        try {
            showToast(_epT('client_app.endpoints.circuit_resetting', null, 'Resetting circuit breaker...'));
            const res = await fetch(url, { method: 'POST' });
            if (res.ok) {
                const data = await res.json();
                reloadWithToast(data.message || _epT('client_app.endpoints.circuit_reset_success', null, 'Circuit breaker reset to CLOSED'));
            } else {
                showToast(await readApiError(res, _epT('client_app.endpoints.circuit_reset_failed', null, 'Failed to reset circuit breaker')), 'error');
            }
        } catch (err) {
            showToast(_epT('client_app.endpoints.circuit_reset_network_error', null, 'Network error resetting circuit breaker'), 'error');
        }
    }

    let currentTransformTarget = { id: null, type: 'endpoint' };

    async function loadLatestEventSample() {
        const statusEl = document.getElementById('transform-test-status');
        const sampleEl = document.getElementById('transform-sample-input');
        if (!currentTransformTarget.id || !sampleEl) return;
        if (statusEl) {
            statusEl.textContent = _epT('client_app.endpoints.transform_loading_sample', null, 'Loading latest ingested webhook for this endpoint...');
            statusEl.className = 'font-mono text-xs text-slate-400';
        }
        try {
            const res = await fetch(`/api/endpoints/${encodeURIComponent(currentTransformTarget.id)}/latest-payload`);
            if (res.status === 404) {
                if (statusEl) {
                    statusEl.textContent = _epT('client_app.endpoints.transform_no_events', null, 'No events found for this endpoint yet. Using default sample.');
                    statusEl.className = 'font-mono text-xs text-amber-300';
                }
                return;
            }
            if (!res.ok) throw new Error(_epT('client_app.endpoints.transform_payload_failed', null, 'Failed to load event payload'));
            const detail = await res.json();
            const rawText = detail.payload_preview || (detail.payload ? JSON.stringify(detail.payload, null, 2) : '{}');
            try {
                sampleEl.value = JSON.stringify(JSON.parse(rawText), null, 2);
            } catch (e) {
                sampleEl.value = rawText;
            }
            if (statusEl) {
                statusEl.textContent = _epT('client_app.endpoints.transform_loaded_sample', { event_id: detail.event_id || currentTransformTarget.slug }, `Loaded payload from ${detail.event_id || currentTransformTarget.slug}`);
                statusEl.className = 'font-mono text-xs text-cyan-300';
            }
        } catch (err) {
            if (statusEl) {
                statusEl.textContent = _epT('client_app.endpoints.transform_load_error', { error: err.message }, `Error loading latest event: ${err.message}`);
                statusEl.className = 'font-mono text-xs text-rose-400';
            }
        }
    }

    function openTransformModal(id, name, slug, existingRules) {
        currentTransformTarget = { id, type: 'endpoint', slug };
        document.getElementById('transform-modal-title').textContent = _epT(
            'client_app.endpoints.transform_modal_title',
            { name: name.toUpperCase() },
            `[TRANSFORM // ${name.toUpperCase()}]`
        );

        let formattedRules = '';
        if (existingRules) {
            try {
                const parsed = typeof existingRules === 'string' ? JSON.parse(existingRules) : existingRules;
                formattedRules = JSON.stringify(parsed, null, 2);
            } catch (e) {
                formattedRules = String(existingRules);
            }
        } else {
            formattedRules = JSON.stringify([
                { action: 'rename', from_path: 'order_id', to_path: 'orderId' },
                { action: 'mask', path: 'customer.email', keep_last: 4 },
            ], null, 2);
        }

        document.getElementById('transform-rules-input').value = formattedRules;
        document.getElementById('transform-sample-input').value = JSON.stringify({
            order_id: 'ord_9981',
            customer: { name: 'Jane Doe', email: 'jane@example.com' },
            status: 'paid',
        }, null, 2);
        document.getElementById('transform-test-output').value = '';
        document.getElementById('transform-test-status').textContent = _epT('client_app.endpoints.transform_ready', null, 'Ready to test.');
        openDialogEl(document.getElementById('transform-modal'));
    }

    function closeTransformModal() {
        closeDialogEl(document.getElementById('transform-modal'));
    }

    async function testTransformRules() {
        const rulesRaw = document.getElementById('transform-rules-input').value.trim();
        const sampleRaw = document.getElementById('transform-sample-input').value.trim();
        const statusEl = document.getElementById('transform-test-status');
        const outputEl = document.getElementById('transform-test-output');

        let rules, sample;
        try {
            rules = JSON.parse(rulesRaw);
            if (!Array.isArray(rules)) throw new Error(_epT('client_app.endpoints.transform_rules_must_be_array', null, 'Rules must be an array'));
        } catch (err) {
            statusEl.textContent = _epT('client_app.endpoints.transform_rules_invalid', { error: err.message }, '[ERR] Rules JSON is invalid: ' + err.message);
            statusEl.className = 'font-mono text-xs text-rose-400';
            return;
        }

        try {
            sample = JSON.parse(sampleRaw);
        } catch (err) {
            statusEl.textContent = _epT('client_app.endpoints.transform_sample_invalid', { error: err.message }, '[ERR] Sample Payload JSON is invalid: ' + err.message);
            statusEl.className = 'font-mono text-xs text-rose-400';
            return;
        }

        statusEl.textContent = _epT('client_app.endpoints.transform_running', null, 'Running transformation test...');
        statusEl.className = 'font-mono text-xs text-slate-400';

        try {
            const res = await fetch('/api/transform/test', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ payload: sample, rules }),
            });
            if (!res.ok) {
                const errPrefix = _epT('client_public.core.toast_err_prefix', null, '[ERR] ');
                statusEl.textContent = errPrefix + await readApiError(res, _epT('client_app.endpoints.transform_test_failed', null, 'Transformation test failed'));
                statusEl.className = 'font-mono text-xs text-rose-400';
                return;
            }
            const data = await res.json();
            if (data.success) {
                outputEl.value = JSON.stringify(data.transformed_payload, null, 2);
                const modifiedLabel = data.was_modified
                    ? _epT('client_app.endpoints.transform_yes', null, 'YES')
                    : _epT('client_app.endpoints.transform_no', null, 'NO');
                const latencyVal = window.DeadHookI18n ? window.DeadHookI18n.formatNumber(data.latency_ms) : data.latency_ms;
                statusEl.textContent = _epT('client_app.endpoints.transform_test_ok', { ms: latencyVal, modified: modifiedLabel }, `[OK] Executed in ${latencyVal}ms (Modified: ${modifiedLabel})`);
                statusEl.className = 'font-mono text-xs text-cyan-300';
            } else {
                const errPrefix = _epT('client_public.core.toast_err_prefix', null, '[ERR] ');
                statusEl.textContent = errPrefix + extractErrorMessage(data, _epT('client_app.endpoints.transform_unknown_error', null, 'Unknown error'));
                statusEl.className = 'font-mono text-xs text-rose-400';
            }
        } catch (err) {
            statusEl.textContent = _epT('client_app.endpoints.transform_test_network_error', null, '[ERR] Network error running test');
            statusEl.className = 'font-mono text-xs text-rose-400';
        }
    }

    function showTransformModalError(message) {
        const errEl = document.getElementById('transform-modal-error');
        if (errEl) {
            errEl.textContent = message || '';
            errEl.hidden = !message;
        }
    }

    let saveTransformInFlight = false;
    async function saveTransformRules() {
        if (saveTransformInFlight) return;
        showTransformModalError('');
        const rulesRaw = document.getElementById('transform-rules-input').value.trim();
        let rules = null;
        if (rulesRaw) {
            try {
                rules = JSON.parse(rulesRaw);
                if (!Array.isArray(rules)) throw new Error(_epT('client_app.endpoints.transform_rules_must_be_array', null, 'Rules must be an array'));
            } catch (err) {
                showTransformModalError(_epT('client_app.endpoints.transform_save_invalid', null, 'Rules must be a valid JSON array'));
                return;
            }
        }

        saveTransformInFlight = true;
        const saveBtn = document.getElementById('transform-save-btn');
        if (saveBtn) saveBtn.disabled = true;
        try {
            const res = await fetch(`/api/endpoints/${currentTransformTarget.id}`, {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ transformation_rules: rules }),
            });
            if (res.ok) {
                closeTransformModal();
                reloadWithToast(_epT('client_app.endpoints.transform_save_success', null, 'Transformation rules saved successfully!'));
            } else {
                showTransformModalError(await readApiError(res, _epT('client_app.endpoints.transform_save_failed', null, 'Error saving rules')));
            }
        } catch (err) {
            showTransformModalError(_epT('client_app.endpoints.transform_save_network_error', null, 'Network error saving rules'));
        } finally {
            saveTransformInFlight = false;
            if (saveBtn) saveBtn.disabled = false;
        }
    }

    function closeEditEndpointModal() {
        closeDialogEl(document.getElementById('edit-endpoint-modal'));
    }

    async function openEditEndpointModal(epId) {
        const dlg = document.getElementById('edit-endpoint-modal');
        const errEl = document.getElementById('edit-ep-error');
        if (!dlg || !epId) return;
        if (errEl) {
            errEl.textContent = '';
            errEl.hidden = true;
        }
        document.getElementById('edit-ep-id').value = epId;
        document.getElementById('edit-ep-provider-secret').value = '';
        const proxyEl = document.getElementById('edit-ep-egress-proxy');
        if (proxyEl) proxyEl.value = '';
        openDialogEl(dlg);
        try {
            const res = await fetch(`/api/endpoints/${encodeURIComponent(epId)}`, { cache: 'no-store' });
            if (!res.ok) {
                if (errEl) {
                    errEl.textContent = await readApiError(res, _epT('client_app.endpoints.load_failed', null, 'Failed to load endpoint settings'));
                    errEl.hidden = false;
                }
                return;
            }
            const ep = await res.json();
            document.getElementById('edit-ep-name').value = ep.name || '';
            document.getElementById('edit-ep-provider').value = ep.provider || 'generic';
            document.getElementById('edit-ep-target').value = ep.target_url || '';
            document.getElementById('edit-ep-retries').value = ep.max_retries ?? 5;
            document.getElementById('edit-ep-timeout').value = ep.timeout_sec ?? 10;
            document.getElementById('edit-ep-rate').value = ep.rate_limit_per_minute ?? 60;
            document.getElementById('edit-ep-burst').value = ep.rate_limit_burst ?? 10;
            document.getElementById('edit-ep-filter-include').value = ep.filter_events_include || '';
            document.getElementById('edit-ep-filter-exclude').value = ep.filter_events_exclude || '';
            if (proxyEl) {
                proxyEl.value = '';
                if (ep.egress_proxy_url) proxyEl.placeholder = ep.egress_proxy_url;
            }
        } catch (_) {
            if (errEl) {
                errEl.textContent = _epT('client_app.auth.network_error', null, 'Network error. Please try again.');
                errEl.hidden = false;
            }
        }
    }

    let editEndpointInFlight = false;
    async function submitEditEndpoint(e) {
        e.preventDefault();
        if (editEndpointInFlight) return;
        const epId = document.getElementById('edit-ep-id').value;
        const errEl = document.getElementById('edit-ep-error');
        const submitBtn = document.getElementById('edit-ep-submit-btn');
        if (errEl) {
            errEl.textContent = '';
            errEl.hidden = true;
        }
        const payload = {
            name: document.getElementById('edit-ep-name').value.trim(),
            provider: document.getElementById('edit-ep-provider').value,
            target_url: document.getElementById('edit-ep-target').value.trim(),
            max_retries: Number(document.getElementById('edit-ep-retries').value),
            timeout_sec: Number(document.getElementById('edit-ep-timeout').value),
            rate_limit_per_minute: Number(document.getElementById('edit-ep-rate').value),
            rate_limit_burst: Number(document.getElementById('edit-ep-burst').value),
            filter_events_include: document.getElementById('edit-ep-filter-include').value.trim() || null,
            filter_events_exclude: document.getElementById('edit-ep-filter-exclude').value.trim() || null,
        };
        const proxyVal = document.getElementById('edit-ep-egress-proxy').value.trim();
        if (proxyVal) {
            payload.egress_proxy_url = proxyVal;
        }
        const secretVal = document.getElementById('edit-ep-provider-secret').value.trim();
        if (secretVal) {
            payload.provider_secret = secretVal;
        }

        editEndpointInFlight = true;
        if (submitBtn) submitBtn.disabled = true;
        try {
            const res = await fetch(`/api/endpoints/${encodeURIComponent(epId)}`, {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload),
            });
            if (res.ok) {
                closeEditEndpointModal();
                reloadWithToast(_epT('client_app.endpoints.edit_success', null, 'Endpoint updated'));
            } else if (errEl) {
                errEl.textContent = await readApiError(res, _epT('client_app.endpoints.edit_failed', null, 'Failed to update endpoint'));
                errEl.hidden = false;
            }
        } catch (_) {
            if (errEl) {
                errEl.textContent = _epT('client_app.auth.network_error', null, 'Network error. Please try again.');
                errEl.hidden = false;
            }
        } finally {
            editEndpointInFlight = false;
            if (submitBtn) submitBtn.disabled = false;
        }
    }

    let currentSchemaEndpoint = null;

    function openSchemaModal(epId, epName) {
        currentSchemaEndpoint = epId;
        document.getElementById('schema-modal-name').textContent = epName.toUpperCase();
        document.getElementById('schema-field-count').textContent = '-';
        document.getElementById('schema-active-count').textContent = '-';
        document.getElementById('schema-last-observed').textContent = '-';
        document.getElementById('schema-fields-list').replaceChildren();
        document.getElementById('schema-drifts-list').replaceChildren();
        const status = document.getElementById('schema-status');
        status.textContent = _epT('client_app.endpoints.schema_loading', null, 'Loading...');
        status.className = 'font-mono text-xs text-slate-400';
        openDialogEl(document.getElementById('schema-modal'));
        loadSchemaData(epId);
    }

    function closeSchemaModal() {
        currentSchemaEndpoint = null;
        closeDialogEl(document.getElementById('schema-modal'));
    }

    async function loadSchemaData(epId) {
        const status = document.getElementById('schema-status');
        try {
            const [schemaRes, driftRes] = await Promise.all([
                fetch(`/api/endpoints/${encodeURIComponent(epId)}/schema`),
                fetch(`/api/endpoints/${encodeURIComponent(epId)}/schema/drifts?limit=50`),
            ]);
            if (!schemaRes.ok || !driftRes.ok) {
                status.textContent = _epT('client_app.endpoints.schema_load_failed', null, 'Unable to load schema data.');
                status.className = 'font-mono text-xs text-rose-400';
                return;
            }
            const schema = await schemaRes.json();
            const drifts = await driftRes.json();
            renderSchemaFields(schema);
            renderSchemaDrifts(drifts);
            status.textContent = schema.field_count
                ? _epT('client_app.endpoints.schema_loaded', null, 'Baseline loaded.')
                : _epT('client_app.endpoints.schema_no_payload', null, 'No payload observed yet. The first event starts the baseline.');
            status.className = 'font-mono text-xs text-slate-400';
        } catch (err) {
            status.textContent = _epT('client_app.endpoints.schema_network_error', null, 'Network error loading schema data.');
            status.className = 'font-mono text-xs text-rose-400';
        }
    }

    function schemaTypeList(types) {
        return Array.isArray(types) && types.length ? types.join(', ') : '-';
    }

    function renderSchemaFields(schema) {
        const fmtCount = (n) => (window.DeadHookI18n ? window.DeadHookI18n.formatNumber(n) : String(n));
        document.getElementById('schema-field-count').textContent = fmtCount(schema.field_count || 0);
        document.getElementById('schema-active-count').textContent = fmtCount(schema.active_field_count || 0);
        document.getElementById('schema-last-observed').textContent = schema.last_observed_at
            ? _epFormatDate(schema.last_observed_at)
            : '-';

        const list = document.getElementById('schema-fields-list');
        list.replaceChildren();
        if (!schema.fields || schema.fields.length === 0) {
            const empty = document.createElement('div');
            empty.className = 'font-mono text-xs text-slate-400';
            empty.textContent = _epT('client_app.endpoints.schema_no_fields', null, 'No fields recorded.');
            list.appendChild(empty);
            return;
        }
        for (const field of schema.fields) {
            const row = document.createElement('div');
            row.className = 'px-2.5 py-2 bg-[#02050a] border border-white/10';
            const name = document.createElement('div');
            name.className = 'font-mono text-xs text-slate-200 break-all';
            name.textContent = field.path;
            const meta = document.createElement('div');
            meta.className = 'font-mono text-xs text-slate-400 mt-0.5';
            const tags = [schemaTypeList(field.types)];
            if (field.is_baseline) tags.push(_epT('client_app.endpoints.schema_tag_baseline', null, 'baseline'));
            if (!field.is_active) tags.push(_epT('client_app.endpoints.schema_tag_inactive', null, 'inactive'));
            tags.push(_epT('client_app.endpoints.schema_tag_seen', { count: fmtCount(field.seen_count) }, `seen ${field.seen_count}x`));
            meta.textContent = tags.join(' // ');
            row.appendChild(name);
            row.appendChild(meta);
            list.appendChild(row);
        }
    }

    function renderSchemaDrifts(drifts) {
        const list = document.getElementById('schema-drifts-list');
        list.replaceChildren();
        if (!drifts || drifts.length === 0) {
            const empty = document.createElement('div');
            empty.className = 'font-mono text-xs text-slate-400';
            empty.textContent = _epT('client_app.endpoints.schema_no_changes', null, 'No changes recorded.');
            list.appendChild(empty);
            return;
        }
        const colors = {
            field_added: 'text-amber-300',
            field_removed: 'text-rose-300',
            field_readded: 'text-cyan-300',
            type_changed: 'text-purple-300',
        };
        for (const drift of drifts) {
            const row = document.createElement('div');
            row.className = 'px-2.5 py-2 bg-[#02050a] border border-white/10';
            const head = document.createElement('div');
            head.className = 'font-mono text-xs font-semibold uppercase ' + (colors[drift.change_type] || 'text-slate-300');
            const driftType = String(drift.change_type || '');
            head.textContent = _epT(
                `client_app.endpoints.schema_drift_${driftType}`,
                null,
                driftType.replace(/_/g, ' ')
            );
            const path = document.createElement('div');
            path.className = 'font-mono text-xs text-slate-200 break-all mt-0.5';
            path.textContent = drift.field_path;
            const time = document.createElement('div');
            time.className = 'font-mono text-xs text-slate-400 mt-0.5';
            time.textContent = drift.detected_at ? _epFormatDate(drift.detected_at) : '-';
            row.appendChild(head);
            row.appendChild(path);
            row.appendChild(time);
            list.appendChild(row);
        }
    }

    async function resetSchemaBaseline() {
        if (!currentSchemaEndpoint) return;
        const schemaErr = document.getElementById('schema-modal-error');
        if (schemaErr) {
            schemaErr.textContent = '';
            schemaErr.hidden = true;
        }
        const ok = await DeadHookHud.confirmModal({
            title: _epT('client_app.endpoints.schema_reset_title', null, 'RESET SCHEMA BASELINE'),
            message: _epT('client_app.endpoints.schema_reset_msg', null, 'Reset the schema baseline? The next event starts a new baseline while drift history is kept.'),
            confirmLabel: _epT('client_app.endpoints.schema_reset_confirm', null, 'RESET BASELINE'),
            cancelLabel: _epT('client_app.dashboard.confirm_abort', null, 'ABORT'),
            tone: 'amber',
        });
        if (!ok) return;

        try {
            const res = await fetch(
                `/api/endpoints/${encodeURIComponent(currentSchemaEndpoint)}/schema/reset`,
                { method: 'POST' }
            );
            if (res.ok) {
                showToast(_epT('client_app.endpoints.schema_reset_success', null, 'Schema baseline reset'));
                await loadSchemaData(currentSchemaEndpoint);
            } else if (schemaErr) {
                schemaErr.textContent = await readApiError(res, _epT('client_app.endpoints.schema_reset_failed', null, 'Failed to reset schema baseline'));
                schemaErr.hidden = false;
            }
        } catch (err) {
            if (schemaErr) {
                schemaErr.textContent = _epT('client_app.endpoints.schema_reset_network_error', null, 'Network error resetting schema baseline');
                schemaErr.hidden = false;
            }
        }
    }
