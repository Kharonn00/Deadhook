// DeadHook page script for landing.html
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
            const i18n = window.DeadHookI18n;
            const hiddenTag = t('client_landing.sim.hidden_tag', null, '[HIDDEN]');
            const PROVIDERS = {
                stripe: {
                    label: t('client_landing.sim.header_prefix', { header: 'Stripe-Signature' }, 'SECURITY HEADER // Stripe-Signature'),
                    sigKey: 'Stripe-Signature',
                    sigMasked: `t=1731790381,v1=•••••••••••••••• ${hiddenTag}`,
                    sigRaw: 't=1731790381,v1=5257a869e7ecebeda32affa62cdca3fa51cad7e77a0e56ff536d0ce8e108d8bd',
                    payload: { id: 'evt_3Q9kL2eZvKYlo2C01', type: 'invoice.payment_succeeded', data: { object: { customer: 'cus_R2m9x', amount_paid: 4900, currency: 'usd' } } }
                },
                shopify: {
                    label: t('client_landing.sim.header_prefix', { header: 'X-Shopify-Hmac-Sha256' }, 'SECURITY HEADER // X-Shopify-Hmac-Sha256'),
                    sigKey: 'X-Shopify-Hmac-Sha256',
                    sigMasked: `•••••••••••••••• ${hiddenTag}`,
                    sigRaw: '9mQ2vL8pT4xK7nR1wB6zF3jH5yD0cA8sE2uG4iM6oP0=',
                    payload: { id: 5910283741, topic: 'orders/paid', shop_domain: 'acme-gear.myshopify.com', total_price: '129.00', currency: 'USD' }
                },
                github: {
                    label: t('client_landing.sim.header_prefix', { header: 'X-Hub-Signature-256' }, 'SECURITY HEADER // X-Hub-Signature-256'),
                    sigKey: 'X-Hub-Signature-256',
                    sigMasked: `sha256=•••••••••••••••• ${hiddenTag}`,
                    sigRaw: 'sha256=757107ea0eb2509fc211221cce984b8a37570b6d7586c22c46f4379c8b043e17',
                    payload: { action: 'completed', repository: { full_name: 'deadhook/core-api' }, workflow_run: { conclusion: 'success', head_branch: 'main' } }
                },
                twilio: {
                    label: t('client_landing.sim.header_prefix', { header: 'X-Twilio-Signature' }, 'SECURITY HEADER // X-Twilio-Signature'),
                    sigKey: 'X-Twilio-Signature',
                    sigMasked: `•••••••••••••••• ${hiddenTag}`,
                    sigRaw: 'RSOYDt4T1cUTdK1PDd93/VVr8B8=',
                    payload: { MessageSid: 'SM8f2c19a0b4e', MessageStatus: 'delivered', To: '+15550199', From: '+15550100' }
                }
            };

            let currentProvider = 'stripe';
            let revealed = false;
            let backoffTimer = null;
            let spotlightTimer = null;
            let statusFlashTimer = null;
            let savedStatusPill = null;
            let payloadTypeRaf = null;
            let activeLogTyping = null;

            const prefersReduced = () => typeof window.matchMedia === 'function'
                && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
            const simulatorEl = document.getElementById('simulator');
            const locateBtn = document.getElementById('sim-locate-btn');
            const simConduit = document.getElementById('sim-conduit');
            const statusPill = document.getElementById('sim-status-pill');
            const simDot = document.getElementById('sim-dot');
            const step1 = document.getElementById('sim-step-1');
            const step2 = document.getElementById('sim-step-2');
            const step3 = document.getElementById('sim-step-3');
            const step4 = document.getElementById('sim-step-4');
            const step3Val = document.getElementById('sim-step-3-val');
            const step4Val = document.getElementById('sim-step-4-val');
            const triggerBtn = document.getElementById('sim-trigger-503');
            const replayBtn = document.getElementById('sim-replay-btn');
            const headerLabel = document.getElementById('sim-header-label');
            const sigKey = document.getElementById('sim-sig-key');
            const sigVal = document.getElementById('sim-sig-val');
            const revealBtn = document.getElementById('sim-reveal-sig');
            const payloadPre = document.getElementById('sim-payload-pre');
            const simLogList = document.getElementById('sim-log-list');

            function resetStepTones() {
                [step1, step2, step3, step4].forEach((el) => {
                    if (!el) return;
                    el.classList.remove('dh-step-node--error', 'dh-step-node--warn', 'dh-step-node--success', 'dh-step-node--pulse');
                });
            }

            function pulseNode(el, toneClass) {
                if (!el) return;
                el.classList.add(toneClass);
                if (!prefersReduced()) {
                    void el.offsetWidth;
                    el.classList.add('dh-step-node--pulse');
                }
            }

            function clearStatusFlash(restore = false) {
                if (statusFlashTimer !== null) {
                    window.clearTimeout(statusFlashTimer);
                    statusFlashTimer = null;
                }
                if (restore && savedStatusPill && statusPill) {
                    statusPill.className = savedStatusPill.className;
                    statusPill.textContent = savedStatusPill.textContent;
                }
                savedStatusPill = null;
            }

            function stopPayloadTyping() {
                if (payloadTypeRaf !== null) {
                    window.cancelAnimationFrame(payloadTypeRaf);
                    payloadTypeRaf = null;
                }
                if (payloadPre) payloadPre.classList.remove('dh-type-caret');
            }


            function typeHighlightedJson(el, jsonObj, durationMs = 520) {
                if (!el) return;
                stopPayloadTyping();
                const rawJson = JSON.stringify(jsonObj, null, 2);
                const highlightedHtml = window.DeadHookHud
                    ? window.DeadHookHud.highlightJson(rawJson)
                    : null;

                if (prefersReduced() || durationMs <= 0) {
                    if (highlightedHtml !== null) {
                        el.innerHTML = highlightedHtml;
                    } else {
                        el.textContent = rawJson;
                    }
                    return;
                }

                const tmp = document.createElement('div');
                if (highlightedHtml !== null) {
                    tmp.innerHTML = highlightedHtml;
                } else {
                    tmp.textContent = rawJson;
                }

                const walker = document.createTreeWalker(tmp, NodeFilter.SHOW_TEXT);
                const segments = [];
                let totalChars = 0;
                let node;
                while ((node = walker.nextNode())) {
                    const text = node.nodeValue || '';
                    if (text.length > 0) {
                        segments.push({ node, text });
                        totalChars += text.length;
                        node.nodeValue = '';
                    }
                }

                el.replaceChildren(...tmp.childNodes);
                if (totalChars === 0) return;

                el.classList.add('dh-type-caret');
                const startMs = performance.now();

                const tick = (nowMs) => {
                    const progress = Math.max(0, Math.min(1, (nowMs - startMs) / durationMs));
                    const targetChars = Math.floor(progress * totalChars);
                    let remaining = targetChars;

                    for (let i = 0; i < segments.length; i++) {
                        const seg = segments[i];
                        if (remaining <= 0) {
                            seg.node.nodeValue = '';
                        } else if (remaining >= seg.text.length) {
                            seg.node.nodeValue = seg.text;
                            remaining -= seg.text.length;
                        } else {
                            seg.node.nodeValue = seg.text.slice(0, remaining);
                            remaining = 0;
                        }
                    }

                    if (progress < 1) {
                        payloadTypeRaf = window.requestAnimationFrame(tick);
                    } else {
                        payloadTypeRaf = null;
                        el.classList.remove('dh-type-caret');
                    }
                };

                payloadTypeRaf = window.requestAnimationFrame(tick);
            }


            function flushActiveLogTyping() {
                if (!activeLogTyping) return;
                if (activeLogTyping.rafId !== null) {
                    window.cancelAnimationFrame(activeLogTyping.rafId);
                }
                if (activeLogTyping.el) {
                    activeLogTyping.el.textContent = activeLogTyping.fullText;
                    activeLogTyping.el.classList.remove('dh-type-caret');
                }
                activeLogTyping = null;
            }

            function typeLogText(visualEl, fullText, durationMs = 440) {
                if (!visualEl) return;
                flushActiveLogTyping();
                const text = String(fullText || '');
                if (prefersReduced() || durationMs <= 0 || text.length === 0) {
                    visualEl.textContent = text;
                    visualEl.classList.remove('dh-type-caret');
                    return;
                }

                visualEl.textContent = '';
                visualEl.classList.add('dh-type-caret');
                const startMs = performance.now();
                const state = { rafId: null, el: visualEl, fullText: text };
                activeLogTyping = state;

                const tick = (nowMs) => {
                    if (activeLogTyping !== state) return;
                    const progress = Math.max(0, Math.min(1, (nowMs - startMs) / durationMs));
                    const count = Math.floor(progress * text.length);
                    visualEl.textContent = text.slice(0, count);
                    if (progress < 1) {
                        state.rafId = window.requestAnimationFrame(tick);
                    } else {
                        visualEl.textContent = text;
                        visualEl.classList.remove('dh-type-caret');
                        activeLogTyping = null;
                    }
                };

                state.rafId = window.requestAnimationFrame(tick);
            }


            function appendSimLog(tagText, msgText, toneClass, latencyText) {
                if (!simLogList) return;
                flushActiveLogTyping();

                const row = document.createElement('div');
                row.className = 'dh-sim-log-row';
                row.style.setProperty('--dh-stagger', `${Math.min(simLogList.children.length * 40, 120)}ms`);

                const tagEl = document.createElement('span');
                tagEl.className = `${toneClass} font-semibold shrink-0`;
                tagEl.textContent = `[${tagText}]`;

                const msgWrap = document.createElement('span');
                msgWrap.className = 'text-slate-300 sm:truncate break-words flex-1';

                const srOnly = document.createElement('span');
                srOnly.className = 'dh-sr-only';
                srOnly.textContent = msgText;

                const visualMsg = document.createElement('span');
                visualMsg.setAttribute('data-sim-log-visual', 'true');
                visualMsg.setAttribute('aria-hidden', 'true');

                msgWrap.append(srOnly, visualMsg);

                const latencyEl = document.createElement('span');
                latencyEl.className = 'text-slate-400 tabular-nums shrink-0';
                latencyEl.textContent = latencyText;

                row.append(tagEl, msgWrap, latencyEl);
                simLogList.prepend(row);
                while (simLogList.children.length > 3) {
                    simLogList.lastElementChild.remove();
                }

                typeLogText(visualMsg, msgText, 440);
            }

            function renderProvider(animatePayload = true) {
                const p = PROVIDERS[currentProvider];
                headerLabel.textContent = p.label;
                sigKey.textContent = p.sigKey;
                sigVal.textContent = revealed ? p.sigRaw : p.sigMasked;
                if (animatePayload) {
                    typeHighlightedJson(payloadPre, p.payload, 520);
                } else {
                    stopPayloadTyping();
                    const rawJson = JSON.stringify(p.payload, null, 2);
                    payloadPre.innerHTML = window.DeadHookHud
                        ? window.DeadHookHud.highlightJson(rawJson)
                        : rawJson;
                }
            }

            if (locateBtn && simulatorEl) {
                const showHoverSpotlight = () => simulatorEl.classList.add('dh-sim-spotlight');
                const hideHoverSpotlight = () => {
                    if (spotlightTimer === null) simulatorEl.classList.remove('dh-sim-spotlight');
                };

                locateBtn.addEventListener('mouseenter', showHoverSpotlight);
                locateBtn.addEventListener('focusin', showHoverSpotlight);
                locateBtn.addEventListener('mouseleave', hideHoverSpotlight);
                locateBtn.addEventListener('focusout', hideHoverSpotlight);

                locateBtn.addEventListener('click', (e) => {
                    e.preventDefault();
                    const rect = simulatorEl.getBoundingClientRect();
                    const headerOffset = 72;
                    if (rect.top < headerOffset || rect.bottom > window.innerHeight) {
                        simulatorEl.scrollIntoView({
                            behavior: prefersReduced() ? 'auto' : 'smooth',
                            block: 'center',
                        });
                    }

                    if (spotlightTimer !== null) window.clearTimeout(spotlightTimer);
                    simulatorEl.classList.remove('dh-sim-spotlight');
                    if (!prefersReduced()) void simulatorEl.offsetWidth;
                    simulatorEl.classList.add('dh-sim-spotlight');
                    spotlightTimer = window.setTimeout(() => {
                        simulatorEl.classList.remove('dh-sim-spotlight');
                        spotlightTimer = null;
                    }, 1400);

                    if (statusPill) {
                        if (!savedStatusPill) {
                            savedStatusPill = {
                                className: statusPill.className,
                                textContent: statusPill.textContent,
                            };
                        }
                        if (statusFlashTimer !== null) window.clearTimeout(statusFlashTimer);
                        statusPill.className = 'dh-badge dh-badge--cyan';
                        statusPill.textContent = t('client_landing.sim.demo_active_badge', null, 'DEMO // ACTIVE HERE');
                        statusFlashTimer = window.setTimeout(() => {
                            clearStatusFlash(true);
                        }, 1400);
                    }

                    renderProvider(true);
                    const topRow = simLogList?.querySelector('.dh-sim-log-row');
                    const topVisual = topRow?.querySelector('[data-sim-log-visual]');
                    const topSrText = topRow?.querySelector('.dh-sr-only')?.textContent;
                    if (topVisual && topSrText) {
                        typeLogText(topVisual, topSrText, 440);
                    }

                    if (triggerBtn) triggerBtn.focus({ preventScroll: true });
                });
            }

            document.querySelectorAll('[data-sim-provider]').forEach((btn) => {
                btn.addEventListener('click', () => {
                    currentProvider = btn.getAttribute('data-sim-provider');
                    document.querySelectorAll('[data-sim-provider]').forEach((b) => {
                        const active = b === btn;
                        b.setAttribute('aria-pressed', String(active));
                        b.classList.toggle('border-cyan-400/50', active);
                        b.classList.toggle('text-cyan-300', active);
                    });
                    renderProvider(true);
                });
            });

            revealBtn.addEventListener('click', () => {
                revealed = !revealed;
                revealBtn.setAttribute('aria-pressed', String(revealed));
                revealBtn.textContent = revealed
                    ? t('client_landing.sim.btn_hide_secret', null, '[HIDE SECRET]')
                    : t('client_landing.sim.btn_show_secret', null, '[SHOW SECRET]');
                renderProvider(false);
            });

            triggerBtn.addEventListener('click', () => {
                if (backoffTimer) window.clearTimeout(backoffTimer);
                clearStatusFlash(false);
                resetStepTones();
                if (simConduit) simConduit.setAttribute('data-flow-state', 'error');
                simDot.setAttribute('data-state', 'error');
                statusPill.className = 'dh-badge dh-badge--crimson';
                statusPill.textContent = t('client_landing.sim.status_503_down', null, '503 ORIGIN DOWN');
                step3Val.className = 'text-rose-300 font-semibold mt-1';
                step3Val.textContent = t('client_landing.sim.step3_503', null, '503 Unavailable');
                step4Val.className = 'text-amber-300 font-semibold mt-1';
                step4Val.textContent = t('client_landing.sim.step4_backoff_queued', null, 'Backoff Queued');
                pulseNode(step3, 'dh-step-node--error');
                const errLatency = i18n ? i18n.formatMs(41) : '41 ms';
                appendSimLog(
                    t('client_landing.sim.log_tag_503', null, '503 ERR'),
                    t('client_landing.sim.log_msg_503', { provider: currentProvider }, `POST /wh/${currentProvider} -> 503 Service Unavailable`),
                    'text-rose-300',
                    errLatency
                );

                const completeBuffering = () => {
                    if (simConduit) simConduit.setAttribute('data-flow-state', 'backoff');
                    pulseNode(step2, 'dh-step-node--warn');
                    pulseNode(step4, 'dh-step-node--error');
                    const bufferedStatus = t('client_landing.sim.status_dlq_buffered', null, 'DLQ BUFFERED // 503');
                    if (window.DeadHookHud?.scramble) {
                        window.DeadHookHud.scramble(statusPill, bufferedStatus, 180);
                    } else {
                        statusPill.textContent = bufferedStatus;
                    }
                    step4Val.className = 'text-rose-300 font-semibold mt-1';
                    step4Val.textContent = t('client_landing.sim.step4_dlq_buffered', null, 'DLQ Buffered');
                    appendSimLog(
                        t('client_landing.sim.log_tag_buffered', null, 'BUFFERED'),
                        t('client_landing.sim.log_msg_buffered', null, 'AES-256-GCM encrypted & queued in DLQ · Ready to replay'),
                        'text-amber-300',
                        t('client_landing.sim.log_latency_safe', null, 'safe')
                    );
                    replayBtn.disabled = false;
                };


                if (prefersReduced()) {
                    completeBuffering();
                } else {
                    backoffTimer = window.setTimeout(completeBuffering, 560);
                }
            });

            replayBtn.addEventListener('click', () => {
                if (backoffTimer) window.clearTimeout(backoffTimer);
                clearStatusFlash(false);
                resetStepTones();
                if (simConduit) simConduit.setAttribute('data-flow-state', 'replayed');
                simDot.setAttribute('data-state', 'live');
                statusPill.className = 'dh-badge dh-badge--emerald';
                const replayedStatus = t('client_landing.sim.status_replayed_ok', null, 'REPLAYED // 200 OK');
                if (window.DeadHookHud?.scramble) {
                    window.DeadHookHud.scramble(statusPill, replayedStatus, 200);
                } else {
                    statusPill.textContent = replayedStatus;
                }
                const okLatency = i18n ? i18n.formatMs(18) : '18 ms';
                step3Val.className = 'text-emerald-300 font-semibold mt-1';
                step3Val.textContent = t('client_landing.sim.step3_200_ok', { ms: okLatency }, `200 OK (${okLatency})`);
                step4Val.className = 'text-emerald-300 font-semibold mt-1';
                step4Val.textContent = t('client_landing.sim.step4_delivered', null, 'Delivered');
                pulseNode(step3, 'dh-step-node--success');
                pulseNode(step4, 'dh-step-node--success');
                appendSimLog(
                    t('client_landing.sim.log_tag_200', null, '200 OK'),
                    t('client_landing.sim.log_msg_replayed', { provider: currentProvider }, `Raw bytes intact · ${currentProvider} webhook replayed`),
                    'text-emerald-300',
                    okLatency
                );
                replayBtn.disabled = true;
            });

            // Interactive pipeline tabs (with Arrow/Home/End keyboard navigation & signal rail)
            const STAGES = [
                {
                    tag: t('client_landing.stages.s0_tag', null, '[STEP 01 // BUFFER RAW BYTES]'),
                    title: t('client_landing.stages.s0_title', null, 'Preserves the exact byte-for-byte payload'),
                    desc: t('client_landing.stages.s0_desc', null, 'DeadHook stores the raw request body without re-serializing JSON, so downstream HMAC signature checks on your server always match.'),
                    badge: t('client_landing.stages.s0_badge', null, '202 ACCEPTED'),
                },
                {
                    tag: t('client_landing.stages.s1_tag', null, '[STEP 02 // HMAC & SIZE GUARD]'),
                    title: t('client_landing.stages.s1_title', null, 'Verifies provider HMAC signatures at the edge'),
                    desc: t('client_landing.stages.s1_desc', null, 'Checks Stripe, Shopify, GitHub, and Twilio signatures immediately, and rejects malformed or >1 MB payloads before queuing.'),
                    badge: t('client_landing.stages.s1_badge', null, 'HMAC VERIFIED'),
                },
                {
                    tag: t('client_landing.stages.s2_tag', null, '[STEP 03 // ENCRYPT AT REST]'),
                    title: t('client_landing.stages.s2_title', null, 'Encrypts payloads and secrets with AES-256-GCM'),
                    desc: t('client_landing.stages.s2_desc', null, 'Encrypts raw payloads, headers, and signing secrets with AES-256-GCM before database persistence so events survive deploys and outages.'),
                    badge: t('client_landing.stages.s2_badge', null, 'AES-256-GCM'),
                },
                {
                    tag: t('client_landing.stages.s3_tag', null, '[STEP 04 // EXPONENTIAL RETRY]'),
                    title: t('client_landing.stages.s3_title', null, 'Retries with exponential backoff and full jitter'),
                    desc: t('client_landing.stages.s3_desc', null, 'When your origin returns 5xx, 429, or times out, background workers retry with increasing delays and jitter to prevent thundering herds.'),
                    badge: t('client_landing.stages.s3_badge', null, 'BACKOFF + JITTER'),
                },
                {
                    tag: t('client_landing.stages.s4_tag', null, '[STEP 05 // DLQ & RECOVERY]'),
                    title: t('client_landing.stages.s4_title', null, 'Isolates failures in the DLQ for one-click replay'),
                    desc: t('client_landing.stages.s4_desc', null, 'Exhausted retries and 4xx errors move to the dead-letter queue (DLQ). Inspect the response, fix your bug, and replay single events or batches.'),
                    badge: t('client_landing.stages.s4_badge', null, 'DLQ READY'),
                }
            ];

            const pipeTabs = Array.from(document.querySelectorAll('[data-pipe-stage]'));
            const pipeDetail = document.getElementById('pipe-detail');
            const pipeProgress = document.getElementById('pipe-progress-bar');

            function selectPipeStage(idx, moveFocus = false) {
                const safeIdx = ((idx % STAGES.length) + STAGES.length) % STAGES.length;
                const s = STAGES[safeIdx];
                const activeTab = pipeTabs[safeIdx];
                pipeTabs.forEach((t, i) => {
                    const sel = i === safeIdx;
                    t.setAttribute('aria-selected', String(sel));
                    t.setAttribute('tabindex', sel ? '0' : '-1');
                    t.classList.toggle('border-cyan-400/50', sel);
                    t.classList.toggle('bg-cyan-500/[0.06]', sel);
                });
                if (pipeProgress) {
                    pipeProgress.style.setProperty('--dh-pipe-ratio', String((safeIdx + 1) / STAGES.length));
                }
                if (pipeDetail && activeTab) {
                    pipeDetail.setAttribute('aria-labelledby', activeTab.id);
                    if (!prefersReduced()) {
                        pipeDetail.classList.remove('dh-pipe-detail-enter');
                        void pipeDetail.offsetWidth;
                        pipeDetail.classList.add('dh-pipe-detail-enter');
                    }
                }
                const tagEl = document.getElementById('pipe-detail-tag');
                const badgeEl = document.getElementById('pipe-detail-badge');
                if (window.DeadHookHud?.scramble && !prefersReduced()) {
                    window.DeadHookHud.scramble(tagEl, s.tag, 160);
                    window.DeadHookHud.scramble(badgeEl, s.badge, 140);
                } else {
                    if (tagEl) tagEl.textContent = s.tag;
                    if (badgeEl) badgeEl.textContent = s.badge;
                }
                document.getElementById('pipe-detail-title').textContent = s.title;
                document.getElementById('pipe-detail-desc').textContent = s.desc;
                if (moveFocus && activeTab) activeTab.focus();
            }

            pipeTabs.forEach((tab, i) => {
                tab.addEventListener('click', () => selectPipeStage(i, false));
                tab.addEventListener('keydown', (e) => {
                    if (e.key === 'ArrowRight') {
                        e.preventDefault();
                        selectPipeStage(i + 1, true);
                    } else if (e.key === 'ArrowLeft') {
                        e.preventDefault();
                        selectPipeStage(i - 1, true);
                    } else if (e.key === 'Home') {
                        e.preventDefault();
                        selectPipeStage(0, true);
                    } else if (e.key === 'End') {
                        e.preventDefault();
                        selectPipeStage(pipeTabs.length - 1, true);
                    }
                });
            });

            // Scroll-triggered telemetry reveal fallback for browsers without view() scroll-driven animations

            const revealEls = Array.from(document.querySelectorAll('.dh-reveal'));
            const supportsScrollDriven = typeof CSS !== 'undefined'
                && typeof CSS.supports === 'function'
                && CSS.supports('(animation-timeline: view()) and (animation-range: entry)');
            if (revealEls.length) {
                if (prefersReduced() || supportsScrollDriven || typeof IntersectionObserver !== 'function') {
                    revealEls.forEach((el) => el.classList.add('dh-reveal--visible'));
                } else {
                    const revealObserver = new IntersectionObserver((entries, obs) => {
                        entries.forEach((entry) => {
                            if (entry.isIntersecting) {
                                entry.target.classList.add('dh-reveal--visible');
                                obs.unobserve(entry.target);
                            }
                        });
                    }, { threshold: 0.12 });
                    revealEls.forEach((el) => revealObserver.observe(el));
                }
            }

            renderProvider(true);
            const initialLogEl = document.getElementById('sim-initial-log-text');
            if (initialLogEl) {
                typeLogText(initialLogEl, initialLogEl.textContent.trim(), 560);
            }
        })();
