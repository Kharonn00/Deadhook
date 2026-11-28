// DeadHook page script for endpoints.html
// Extracted verbatim from the inline <script> in this template (Wave 3
// externalization). Jinja {# ... #} comments were stripped; everything
// else is byte-identical. Classic script (no defer/module): ordering vs
// app-core.js is preserved by its position in the template body.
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
                    .toLowerCase()
                    .replace(/[^a-z0-9_-]+/g, '-')
                    .replace(/^-+|-+$/g, '')
                    .slice(0, 48);
            });
        }

        const params = new URLSearchParams(window.location.search);
        const linkedProvider = params.get('oauth_linked');
        const oauthErr = params.get('error');
        if (linkedProvider) {
            showToast(`${linkedProvider.toUpperCase()} account linked successfully`);
            window.history.replaceState({}, '', window.location.pathname + window.location.hash);
        } else if (oauthErr) {
            showToast(oauthErr, 'error');
            window.history.replaceState({}, '', window.location.pathname + window.location.hash);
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
        document.getElementById('twofa-enable-form')?.addEventListener('submit', submitEnableTwoFactor);
        document.getElementById('twofa-disable-form')?.addEventListener('submit', submitDisableTwoFactor);
        document.getElementById('dest-add-form')?.addEventListener('submit', submitAddDestination);

        document.addEventListener('input', (e) => {
            const el = e.target instanceof Element ? e.target.closest('[data-cli-target-input]') : null;
            if (!el) return;
            updateCliCommand(el.dataset.epId, el.dataset.epSlug, el.dataset.baseUrl, el.value);
        });

        document.addEventListener('click', (e) => {
            const btn = e.target instanceof Element ? e.target.closest('[data-action]') : null;
            if (!btn) return;
            const action = btn.getAttribute('data-action');
            switch (action) {
                case 'validate-mtls':
                    validateMtlsInputs(btn.dataset.certId, btn.dataset.keyId, btn.dataset.caId, btn.dataset.resultId);
                    break;
                case 'reset-circuit':
                    resetCircuit(btn.dataset.epId);
                    break;
                case 'toggle-dest':
                    toggleDestination(btn.dataset.epId, btn.dataset.destId, btn.dataset.nextActive === 'true');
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
                    copyToClipboard(btn.dataset.copyText || '');
                    break;
                case 'copy-el-text':
                    copyToClipboard(document.getElementById(btn.dataset.targetId)?.textContent || '');
                    break;
                case 'copy-el-value':
                    copyToClipboard(document.getElementById(btn.dataset.targetId)?.value || '');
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
                    copyTwoFactorBackupCodes();
                    break;
                case 'print-2fa-backup':
                    printTwoFactorBackupCodes();
                    break;
                case 'unlink-oauth':
                    unlinkOAuthProvider(btn.dataset.provider);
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
                        cbBadge.className = 'dh-badge dh-badge--crimson';
                        cbBadge.textContent = `CIRCUIT: OPEN (${Math.round(pt.cooldown_remaining_sec || 0)}s)`;
                    } else if (pt.state === 'half_open') {
                        cbBadge.className = 'dh-badge dh-badge--amber';
                        cbBadge.textContent = 'CIRCUIT: PROBING';
                    } else {
                        cbBadge.className = 'dh-badge dh-badge--cyan';
                        cbBadge.textContent = 'CIRCUIT: CLOSED';
                    }
                }
                if (flapBadge) {
                    flapBadge.hidden = pt.is_flapping !== true;
                }
                const slaStats = (entry.latency && entry.latency.primary_target) || {};
                const slaEl = document.getElementById(`latency-sla-${epId}`);
                if (slaEl) {
                    const p50 = Number(slaStats.p50_ms || 0).toFixed(0);
                    const p95 = Number(slaStats.p95_ms || 0).toFixed(0);
                    const st = String(slaStats.state || 'insufficient_data').toLowerCase();
                    if (st === 'breaching') {
                        slaEl.className = 'dh-badge dh-badge--amber tabular-nums';
                        slaEl.textContent = `SLA BREACHING: P50 ${p50} / P95 ${p95} MS`;
                    } else if (st === 'healthy') {
                        slaEl.className = 'dh-badge dh-badge--cyan tabular-nums';
                        slaEl.textContent = `SLA NOMINAL: P50 ${p50} / P95 ${p95} MS`;
                    } else {
                        slaEl.className = 'dh-badge dh-badge--muted tabular-nums';
                        slaEl.textContent = 'SLA: NO SAMPLES';
                    }
                }
            }
        } catch (e) { /* Ignore transient polling errors. */ }
    }

    async function validateMtlsInputs(certId, keyId, caId, resultId) {
        const certPem = (document.getElementById(certId)?.value || '').trim();
        const keyPem = (document.getElementById(keyId)?.value || '').trim();
        const caPem = (document.getElementById(caId)?.value || '').trim() || null;
        const outEl = document.getElementById(resultId);
        if (!outEl) return;

        if (!certPem || !keyPem) {
            outEl.innerHTML = '<span class="dh-badge dh-badge--crimson">[ENTER CERTIFICATE AND PRIVATE KEY PEM]</span>';
            return;
        }
        outEl.innerHTML = '<span class="dh-badge dh-badge--muted">[VALIDATING X.509...]</span>';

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
                    outEl.innerHTML = '<span class="dh-badge dh-badge--cyan">[VALID X.509 KEYPAIR]</span>';
                } else {
                    const errText = extractErrorMessage(data, 'Validation failed');
                    outEl.innerHTML = `<span class="dh-badge dh-badge--crimson">${escapeHtml(errText)}</span>`;
                }
            } else {
                const errText = await readApiError(res, 'Validation failed');
                outEl.innerHTML = `<span class="dh-badge dh-badge--crimson">${escapeHtml(errText)}</span>`;
            }
        } catch (err) {
            outEl.innerHTML = '<span class="dh-badge dh-badge--crimson">[NETWORK ERROR VALIDATING MTLS]</span>';
        }
    }

    async function rotateSigningSecret(epId, epName) {
        const ok = await DeadHookHud.confirmModal({
            title: 'ROTATE SIGNING SECRET',
            message: `Rotate the outbound X-DeadHook-Signature HMAC secret for "${epName}"? Downstream verifiers must update to the new secret immediately.`,
            confirmLabel: 'ROTATE SECRET',
            cancelLabel: 'ABORT',
            tone: 'amber',
        });
        if (!ok) return;

        try {
            const res = await fetch(`/api/endpoints/${encodeURIComponent(epId)}/rotate-signing-secret`, {
                method: 'POST',
            });
            if (!res.ok) {
                showToast(await readApiError(res, 'Failed to rotate signing secret'), 'error');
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
            showToast('Signing secret rotated');
        } catch (err) {
            showToast('Network error rotating signing secret', 'error');
        }
    }

    let pendingTwoFactorSetup = { secret: '', backupCodes: [] };

    async function initiateTwoFactorSetup() {
        const btn = document.getElementById('twofa-init-btn');
        if (btn) btn.disabled = true;
        try {
            const res = await fetch('/api/auth/2fa/setup', { method: 'POST' });
            if (!res.ok) {
                showToast(await readApiError(res, 'Failed to initiate 2FA setup'), 'error');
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
            showToast('Network error starting 2FA setup', 'error');
        } finally {
            if (btn) btn.disabled = false;
        }
    }

    function copyTwoFactorBackupCodes() {
        if (!pendingTwoFactorSetup.backupCodes.length) return;
        copyToClipboard(pendingTwoFactorSetup.backupCodes.join('\n'));
    }

    function printTwoFactorBackupCodes() {
        if (!pendingTwoFactorSetup.backupCodes.length) return;
        window.print();
    }

    async function submitEnableTwoFactor(e) {
        e.preventDefault();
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
                reloadWithToast(data.message || 'Two-factor authentication enabled');
            } else {
                showToast(await readApiError(res, 'Failed to enable 2FA'), 'error');
            }
        } catch (err) {
            showToast('Network error activating 2FA', 'error');
        }
    }

    async function submitDisableTwoFactor(e) {
        e.preventDefault();
        const ok = await DeadHookHud.confirmModal({
            title: 'DISABLE TWO-FACTOR AUTH',
            message: 'Disable TOTP two-factor authentication on your operator account?',
            confirmLabel: 'DISABLE 2FA',
            cancelLabel: 'KEEP ENABLED',
            tone: 'crimson',
        });
        if (!ok) return;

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
                reloadWithToast(data.message || 'Two-factor authentication disabled');
            } else {
                showToast(await readApiError(res, 'Failed to disable 2FA'), 'error');
            }
        } catch (err) {
            showToast('Network error disabling 2FA', 'error');
        }
    }

    async function unlinkOAuthProvider(provider) {
        if (!provider) return;
        const ok = await DeadHookHud.confirmModal({
            title: 'UNLINK OAUTH PROVIDER',
            message: `Unlink ${provider.toUpperCase()} from your DeadHook account?`,
            confirmLabel: 'UNLINK',
            cancelLabel: 'CANCEL',
            tone: 'crimson',
        });
        if (!ok) return;

        try {
            const res = await fetch(`/api/auth/oauth/${encodeURIComponent(provider)}/unlink`, {
                method: 'POST',
            });
            if (res.ok) {
                const data = await res.json().catch(() => ({}));
                reloadWithToast(data.message || `${provider} account unlinked`);
            } else {
                showToast(await readApiError(res, 'Failed to unlink provider'), 'error');
            }
        } catch (err) {
            showToast('Network error unlinking provider', 'error');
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
                container.innerHTML = '<div class="p-8 text-center font-mono text-xs text-slate-400">Log in to manage developer API keys.</div>';
                return;
            }
            const keys = await res.json();
            if (!keys.length) {
                container.innerHTML = '<div class="p-8 text-center font-mono text-xs text-slate-400">No API keys created yet. Generate one above to access the DeadHook REST API.</div>';
                return;
            }

            container.innerHTML = keys.map((k) => {
                const statusCls = k.is_active ? 'dh-badge--cyan' : 'dh-badge--crimson';
                const statusLabel = k.is_active ? 'ACTIVE' : 'REVOKED';
                const lastUsedText = k.last_used_at
                    ? ` // Last used: ${new Date(k.last_used_at).toLocaleTimeString()}`
                    : ' // Never used';
                return `
                <div class="p-5 flex flex-col sm:flex-row sm:items-center justify-between gap-4">
                    <div>
                        <div class="flex items-center gap-2 flex-wrap">
                            <span class="text-sm font-bold text-white">${escapeHtml(k.name)}</span>
                            <span class="dh-badge dh-badge--violet">${escapeHtml(k.key_prefix)}</span>
                            <span class="dh-badge ${statusCls}">
                                ${statusLabel}
                            </span>
                        </div>
                        <div class="font-mono text-xs text-slate-400 mt-1">
                            Created: ${new Date(k.created_at).toLocaleDateString()} ${new Date(k.created_at).toLocaleTimeString()}${lastUsedText}
                        </div>
                    </div>
                    <div>
                        <button type="button" data-action="revoke-api-key" data-key-id="${encodeURIComponent(k.id)}" class="dh-btn-crimson dh-btn-micro dh-touch">
                            [REVOKE]
                        </button>
                    </div>
                </div>`;
            }).join('');
        } catch (err) {
            container.innerHTML = '<div class="p-8 text-center font-mono text-xs text-rose-400">Failed to load API keys.</div>';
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

    async function submitCreateKey() {
        const name = document.getElementById('new-key-name').value.trim();
        if (!name) {
            showToast('Please provide a name for the key', 'error');
            return;
        }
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
                showToast(await readApiError(res, 'Error generating key'), 'error');
            }
        } catch (err) {
            showToast('Network error generating API key', 'error');
        }
    }

    function finishKeyCreation() {
        closeCreateKeyModal();
        loadApiKeys();
    }

    async function revokeApiKey(keyId) {
        const ok = await DeadHookHud.confirmModal({
            title: 'REVOKE API KEY',
            message: 'Revoke this API key? Any service or CLI tunnel using it will be blocked immediately.',
            confirmLabel: 'REVOKE KEY',
            cancelLabel: 'ABORT',
            tone: 'crimson',
        });
        if (!ok) return;
        try {
            const res = await fetch(`/api/keys/${keyId}`, { method: 'DELETE' });
            if (res.ok) {
                showToast('API key revoked');
                loadApiKeys();
            } else {
                showToast(await readApiError(res, 'Failed to revoke API key'), 'error');
            }
        } catch (err) {
            showToast('Network error revoking API key', 'error');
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
            showToast('Endpoint name cannot be blank', 'error');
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
                    showFieldError('ep-custom-headers', 'Custom headers must be a JSON object of key-value pairs.');
                    return;
                }
                payload.custom_headers = parsedHeaders;
            } catch (err) {
                showFieldError('ep-custom-headers', `Invalid JSON in Custom Headers: ${err.message}`);
                return;
            }
        }

        const transformRulesRaw = document.getElementById('ep-transform-rules').value.trim();
        if (transformRulesRaw) {
            try {
                const parsedRules = JSON.parse(transformRulesRaw);
                if (!Array.isArray(parsedRules)) {
                    showFieldError('ep-transform-rules', 'Transformation rules must be a JSON array of rule objects.');
                    return;
                }
                payload.transformation_rules = parsedRules;
            } catch (err) {
                showFieldError('ep-transform-rules', `Invalid JSON in Transformation Rules: ${err.message}`);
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

        try {
            const res = await fetch('/api/endpoints', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload),
            });
            if (res.ok) {
                reloadWithToast('Endpoint created successfully!');
            } else {
                showToast(await readApiError(res, 'Error creating endpoint'), 'error');
            }
        } catch (err) {
            showToast('Network error creating endpoint', 'error');
        }
    }

    let pendingDeleteEndpoint = { id: null, slug: '' };

    function openDeleteEndpointModal(epId, epName, epSlug, eventCount) {
        pendingDeleteEndpoint = { id: epId, slug: epSlug };
        document.getElementById('delete-ep-name').textContent = epName;
        document.getElementById('delete-ep-slug-code').textContent = `/wh/${epSlug}`;
        document.getElementById('delete-ep-slug-prompt').textContent = epSlug;
        document.getElementById('delete-ep-count').textContent = String(eventCount || 0);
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
                reloadWithToast('Endpoint deleted');
            } else {
                showToast(await readApiError(res, 'Failed to delete endpoint'), 'error');
            }
        } catch (err) {
            showToast('Network error deleting endpoint', 'error');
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

    async function confirmDeleteAccount() {
        const confirmEmail = (document.getElementById('delete-account-email')?.value || '').trim();
        if (!confirmEmail) {
            showToast('Enter your account email to confirm deletion', 'error');
            document.getElementById('delete-account-email')?.focus();
            return;
        }
        const passwordEl = document.getElementById('delete-account-password');
        const totpEl = document.getElementById('delete-account-totp');
        const payload = { confirm_email: confirmEmail };
        if (passwordEl) {
            if (!passwordEl.value) {
                showToast('Enter your current password', 'error');
                passwordEl.focus();
                return;
            }
            payload.password = passwordEl.value;
        }
        if (totpEl) {
            const totpCode = totpEl.value.trim();
            if (!totpCode) {
                showToast('Enter your 2FA code or recovery PIN', 'error');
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
                window.location.replace('/');
                return;
            }
            showToast(await readApiError(res, 'Failed to delete account'), 'error');
        } catch (err) {
            showToast('Network error deleting account', 'error');
        } finally {
            if (btn) btn.disabled = false;
        }
    }

    async function triggerRetentionSweep(epId) {
        const url = epId ? `/api/retention/sweep?endpoint_id=${encodeURIComponent(epId)}` : '/api/retention/sweep';
        try {
            showToast('Starting retention sweep...');
            const res = await fetch(url, { method: 'POST' });
            if (res.ok) {
                const data = await res.json();
                reloadWithToast(data.message);
            } else {
                showToast(await readApiError(res, 'Sweep failed'), 'error');
            }
        } catch (err) {
            showToast('Network error running retention sweep', 'error');
        }
    }

    function openAddDestinationModal(epId, epName) {
        document.getElementById('dest-ep-id').value = epId;
        document.getElementById('dest-ep-name-display').textContent = epName;
        document.getElementById('dest-name').value = '';
        document.getElementById('dest-target-url').value = '';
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
            showToast('Target name cannot be blank', 'error');
            document.getElementById('dest-name')?.focus();
            return;
        }
        if (!targetUrl) {
            showToast('Target URL cannot be blank', 'error');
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

        try {
            const res = await fetch(`/api/endpoints/${epId}/destinations`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload),
            });
            if (res.ok) {
                closeAddDestinationModal();
                reloadWithToast('Fan-out target added successfully!');
            } else {
                showToast(await readApiError(res, 'Error adding target'), 'error');
            }
        } catch (err) {
            showToast('Network error adding target', 'error');
        }
    }


    (function () {
        const revealedIngestUrls = new Map();

        async function resolveSecretIngestUrl(epId) {
            if (revealedIngestUrls.has(epId)) {
                return revealedIngestUrls.get(epId);
            }
            const res = await fetch(`/api/endpoints/${encodeURIComponent(epId)}?reveal=true`, {
                cache: 'no-store',
            });
            if (!res.ok) {
                throw new Error(await readApiError(res, 'Failed to load ingest URL'));
            }
            const data = await res.json().catch(() => ({}));
            if (!data || !data.ingest_url) {
                throw new Error('Ingest URL missing in response');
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
                        btnEl.textContent = '[REVEAL]';
                        return;
                    }

                    btnEl.disabled = true;
                    try {
                        const fullUrl = await resolveSecretIngestUrl(epId);
                        codeEl.textContent = fullUrl;
                        codeEl.dataset.revealed = 'true';
                        btnEl.textContent = '[HIDE]';
                    } catch (err) {
                        showToast(err?.message || 'Failed to load ingest URL', 'error');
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
                            await copyToClipboard(revealedIngestUrls.get(epId));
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
                                showToast('Copied to clipboard');
                                return;
                            } catch (_) {
                                // Fall back to writeText below using the already-started urlPromise.
                            }
                        }
                        const fullUrl = await urlPromise;
                        await copyToClipboard(fullUrl);
                    } catch (err) {
                        showToast(err?.message || 'Failed to copy ingest URL', 'error');
                    }
                });
            });
        });
    })();

    async function toggleDestination(epId, destId, newActiveState) {
        try {
            const res = await fetch(`/api/endpoints/${encodeURIComponent(epId)}/destinations/${encodeURIComponent(destId)}`, {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ is_active: Boolean(newActiveState) }),
            });
            if (res.ok) {
                reloadWithToast(newActiveState ? 'Fan-out destination resumed' : 'Fan-out destination paused');
            } else {
                showToast(await readApiError(res, 'Failed to update destination'), 'error');
            }
        } catch (err) {
            showToast('Network error updating destination', 'error');
        }
    }

    async function deleteDestination(epId, destId, destName) {
        const ok = await DeadHookHud.confirmModal({
            title: 'REMOVE FAN-OUT TARGET',
            message: `Remove fan-out destination "${destName || destId}" from this endpoint?`,
            confirmLabel: 'REMOVE TARGET',
            cancelLabel: 'ABORT',
            tone: 'crimson',
        });
        if (!ok) return;
        try {
            const res = await fetch(`/api/endpoints/${encodeURIComponent(epId)}/destinations/${encodeURIComponent(destId)}`, {
                method: 'DELETE',
            });
            if (res.ok) {
                reloadWithToast('Fan-out destination removed');
            } else {
                showToast(await readApiError(res, 'Failed to remove destination'), 'error');
            }
        } catch (err) {
            showToast('Network error removing destination', 'error');
        }
    }

    async function resetCircuit(epId, destId = null) {
        let url = `/api/endpoints/${encodeURIComponent(epId)}/circuit/reset`;
        if (destId) url += `?destination_id=${encodeURIComponent(destId)}`;
        try {
            showToast('Resetting circuit breaker...');
            const res = await fetch(url, { method: 'POST' });
            if (res.ok) {
                const data = await res.json();
                reloadWithToast(data.message || 'Circuit breaker reset to CLOSED');
            } else {
                showToast(await readApiError(res, 'Failed to reset circuit breaker'), 'error');
            }
        } catch (err) {
            showToast('Network error resetting circuit breaker', 'error');
        }
    }

    let currentTransformTarget = { id: null, type: 'endpoint' };

    async function loadLatestEventSample() {
        const statusEl = document.getElementById('transform-test-status');
        const sampleEl = document.getElementById('transform-sample-input');
        if (!currentTransformTarget.id || !sampleEl) return;
        if (statusEl) {
            statusEl.textContent = 'Loading latest ingested webhook for this endpoint...';
            statusEl.className = 'font-mono text-xs text-slate-400';
        }
        try {
            const listRes = await fetch(`/api/events?endpoint_id=${encodeURIComponent(currentTransformTarget.id)}&limit=1`);
            if (!listRes.ok) throw new Error('Failed to query endpoint events');
            const list = await listRes.json();
            if (!Array.isArray(list) || list.length === 0) {
                if (statusEl) {
                    statusEl.textContent = 'No events found for this endpoint yet. Using default sample.';
                    statusEl.className = 'font-mono text-xs text-amber-300';
                }
                return;
            }
            const detailRes = await fetch(`/api/events/${encodeURIComponent(list[0].id)}`);
            if (!detailRes.ok) throw new Error('Failed to load event payload');
            const detail = await detailRes.json();
            const rawText = detail.payload_preview || '{}';
            try {
                sampleEl.value = JSON.stringify(JSON.parse(rawText), null, 2);
            } catch (e) {
                sampleEl.value = rawText;
            }
            if (statusEl) {
                statusEl.textContent = `Loaded payload from ${list[0].id}`;
                statusEl.className = 'font-mono text-xs text-cyan-300';
            }
        } catch (err) {
            if (statusEl) {
                statusEl.textContent = `Error loading latest event: ${err.message}`;
                statusEl.className = 'font-mono text-xs text-rose-400';
            }
        }
    }

    function openTransformModal(id, name, slug, existingRules) {
        currentTransformTarget = { id, type: 'endpoint', slug };
        document.getElementById('transform-modal-title').textContent = `[TRANSFORM // ${name.toUpperCase()}]`;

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
        document.getElementById('transform-test-status').textContent = 'Ready to test.';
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
            if (!Array.isArray(rules)) throw new Error('Rules must be an array');
        } catch (err) {
            statusEl.textContent = '[ERR] Rules JSON is invalid: ' + err.message;
            statusEl.className = 'font-mono text-xs text-rose-400';
            return;
        }

        try {
            sample = JSON.parse(sampleRaw);
        } catch (err) {
            statusEl.textContent = '[ERR] Sample Payload JSON is invalid: ' + err.message;
            statusEl.className = 'font-mono text-xs text-rose-400';
            return;
        }

        statusEl.textContent = 'Running transformation test...';
        statusEl.className = 'font-mono text-xs text-slate-400';

        try {
            const res = await fetch('/api/transform/test', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ payload: sample, rules }),
            });
            if (!res.ok) {
                statusEl.textContent = '[ERR] ' + await readApiError(res, 'Transformation test failed');
                statusEl.className = 'font-mono text-xs text-rose-400';
                return;
            }
            const data = await res.json();
            if (data.success) {
                outputEl.value = JSON.stringify(data.transformed_payload, null, 2);
                statusEl.textContent = `[OK] Executed in ${data.latency_ms}ms (Modified: ${data.was_modified ? 'YES' : 'NO'})`;
                statusEl.className = 'font-mono text-xs text-cyan-300';
            } else {
                statusEl.textContent = `[ERR] ${extractErrorMessage(data, 'Unknown error')}`;
                statusEl.className = 'font-mono text-xs text-rose-400';
            }
        } catch (err) {
            statusEl.textContent = '[ERR] Network error running test';
            statusEl.className = 'font-mono text-xs text-rose-400';
        }
    }

    async function saveTransformRules() {
        const rulesRaw = document.getElementById('transform-rules-input').value.trim();
        let rules = null;
        if (rulesRaw) {
            try {
                rules = JSON.parse(rulesRaw);
                if (!Array.isArray(rules)) throw new Error('Rules must be an array');
            } catch (err) {
                showToast('Rules must be a valid JSON array', 'error');
                return;
            }
        }

        try {
            const res = await fetch(`/api/endpoints/${currentTransformTarget.id}`, {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ transformation_rules: rules }),
            });
            if (res.ok) {
                closeTransformModal();
                reloadWithToast('Transformation rules saved successfully!');
            } else {
                showToast(await readApiError(res, 'Error saving rules'), 'error');
            }
        } catch (err) {
            showToast('Network error saving rules', 'error');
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
        status.textContent = 'Loading...';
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
                status.textContent = 'Unable to load schema data.';
                status.className = 'font-mono text-xs text-rose-400';
                return;
            }
            const schema = await schemaRes.json();
            const drifts = await driftRes.json();
            renderSchemaFields(schema);
            renderSchemaDrifts(drifts);
            status.textContent = schema.field_count
                ? 'Baseline loaded.'
                : 'No payload observed yet. The first event starts the baseline.';
            status.className = 'font-mono text-xs text-slate-400';
        } catch (err) {
            status.textContent = 'Network error loading schema data.';
            status.className = 'font-mono text-xs text-rose-400';
        }
    }

    function schemaTypeList(types) {
        return Array.isArray(types) && types.length ? types.join(', ') : '-';
    }

    function renderSchemaFields(schema) {
        document.getElementById('schema-field-count').textContent = String(schema.field_count || 0);
        document.getElementById('schema-active-count').textContent = String(schema.active_field_count || 0);
        document.getElementById('schema-last-observed').textContent = schema.last_observed_at
            ? new Date(schema.last_observed_at).toLocaleString()
            : '-';

        const list = document.getElementById('schema-fields-list');
        list.replaceChildren();
        if (!schema.fields || schema.fields.length === 0) {
            const empty = document.createElement('div');
            empty.className = 'font-mono text-xs text-slate-500';
            empty.textContent = 'No fields recorded.';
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
            meta.className = 'font-mono text-[11px] text-slate-400 mt-0.5';
            const tags = [schemaTypeList(field.types)];
            if (field.is_baseline) tags.push('baseline');
            if (!field.is_active) tags.push('inactive');
            tags.push(`seen ${field.seen_count}x`);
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
            empty.className = 'font-mono text-xs text-slate-500';
            empty.textContent = 'No changes recorded.';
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
            head.textContent = String(drift.change_type || '').replace(/_/g, ' ');
            const path = document.createElement('div');
            path.className = 'font-mono text-xs text-slate-200 break-all mt-0.5';
            path.textContent = drift.field_path;
            const time = document.createElement('div');
            time.className = 'font-mono text-[11px] text-slate-500 mt-0.5';
            time.textContent = drift.detected_at ? new Date(drift.detected_at).toLocaleString() : '-';
            row.appendChild(head);
            row.appendChild(path);
            row.appendChild(time);
            list.appendChild(row);
        }
    }

    async function resetSchemaBaseline() {
        if (!currentSchemaEndpoint) return;
        const ok = await DeadHookHud.confirmModal({
            title: 'RESET SCHEMA BASELINE',
            message: 'Reset the schema baseline? The next event starts a new baseline while drift history is kept.',
            confirmLabel: 'RESET BASELINE',
            cancelLabel: 'ABORT',
            tone: 'amber',
        });
        if (!ok) return;

        try {
            const res = await fetch(
                `/api/endpoints/${encodeURIComponent(currentSchemaEndpoint)}/schema/reset`,
                { method: 'POST' }
            );
            if (res.ok) {
                showToast('Schema baseline reset');
                await loadSchemaData(currentSchemaEndpoint);
            } else {
                showToast(await readApiError(res, 'Failed to reset schema baseline'), 'error');
            }
        } catch (err) {
            showToast('Network error resetting schema baseline', 'error');
        }
    }
