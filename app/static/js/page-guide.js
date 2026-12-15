// DeadHook page script for guide.html
// Extracted verbatim from the inline <script> in this template (Wave 3
// externalization). Jinja {# ... #} comments were stripped; everything
// else is byte-identical. Classic script (no defer/module): ordering vs
// app-core.js is preserved by its position in the template body.
    const _guideT = typeof window.dhT === 'function' ? window.dhT : (_k, _v, f) => f;

    function toggleToc() {
        const list = document.getElementById('toc-list');
        const btn = document.getElementById('toc-toggle-btn');
        if (!list || !btn) return;
        const isHidden = list.classList.toggle('hidden');
        btn.setAttribute('aria-expanded', String(!isHidden));
        btn.textContent = isHidden
            ? _guideT('client_public.guide.toc_show', null, '[show]')
            : _guideT('client_public.guide.toc_hide', null, '[hide]');
    }

    function filterProvider(provider) {
        document.querySelectorAll('.guide-tab-btn').forEach((btn) => {
            const active = btn.getAttribute('data-provider-tab') === provider;
            btn.classList.toggle('dh-btn-primary', active);
            btn.classList.toggle('dh-btn-ghost', !active);
            btn.setAttribute('aria-pressed', String(active));
        });
        document.querySelectorAll('.provider-detail').forEach((card) => {
            const matches = provider === 'all' || card.getAttribute('data-provider') === provider;
            card.classList.toggle('hidden', !matches);
        });
        document.getElementById('guide-providers-grid')?.classList.toggle('md:grid-cols-2', provider === 'all');
        window.DeadHookHud?.syncTabGlider?.(document.querySelector('.guide-tab-btn')?.closest('.dh-tab-strip'));
    }

    const presets = {
        rename: {
            before: { "customer_id": "cus_123", "amount_in_cents": 5000, "card_number": "4242424242424242" },
            after: { "user_id": "cus_123", "amount_in_cents": 5000, "card_number": "4242424242424242" }
        },
        mask: {
            before: { "customer_id": "cus_123", "amount_in_cents": 5000, "card_number": "4242424242424242" },
            after: { "customer_id": "cus_123", "amount_in_cents": 5000, "card_number": "************4242" }
        },
        remove: {
            before: { "customer_id": "cus_123", "amount_in_cents": 5000, "card_number": "4242424242424242" },
            after: { "customer_id": "cus_123", "amount_in_cents": 5000 }
        },
        set: {
            before: { "customer_id": "cus_123", "amount_in_cents": 5000 },
            after: { "customer_id": "cus_123", "amount_in_cents": 5000, "environment": "production" }
        }
    };

    function applyPreset(name) {
        const item = presets[name];
        if (!item) return;

        ['rename', 'mask', 'remove', 'set'].forEach((k) => {
            const btn = document.getElementById('pr-' + k);
            if (!btn) return;
            const active = k === name;
            btn.classList.toggle('dh-btn-primary', active);
            btn.classList.toggle('dh-btn-ghost', !active);
            btn.setAttribute('aria-pressed', String(active));
        });

        document.getElementById('payload-before').textContent = JSON.stringify(item.before, null, 2);
        document.getElementById('payload-after').textContent = JSON.stringify(item.after, null, 2);
        window.DeadHookHud?.syncTabGlider?.(document.querySelector('.trans-preset')?.closest('.dh-tab-strip'));
    }

    // Highlight the active TOC section during scroll.
    (function () {
        const tocLinks = Array.from(document.querySelectorAll('[data-toc-link]'));
        if (!tocLinks.length || typeof IntersectionObserver !== 'function') return;

        function setActiveSection(sectionId) {
            tocLinks.forEach((link) => {
                const isActive = link.getAttribute('data-toc-link') === sectionId;
                link.classList.toggle('border-cyan-400', isActive);
                link.classList.toggle('text-cyan-300', isActive);
                link.classList.toggle('bg-cyan-950/30', isActive);
                link.classList.toggle('border-transparent', !isActive);
            });
        }

        const observer = new IntersectionObserver((entries) => {
            const visible = entries
                .filter((e) => e.isIntersecting)
                .sort((a, b) => a.boundingClientRect.top - b.boundingClientRect.top);
            if (visible.length > 0) {
                setActiveSection(visible[0].target.id);
            }
        }, { rootMargin: '-15% 0px -65% 0px', threshold: 0 });

        ['section-1', 'section-2', 'section-3', 'section-4', 'section-5', 'section-6'].forEach((id) => {
            const el = document.getElementById(id);
            if (el) observer.observe(el);
        });
        setActiveSection('section-1');
    })();

    document.getElementById('toc-toggle-btn')?.addEventListener('click', toggleToc);
    document.querySelectorAll('#toc-list a').forEach((link) => {
        link.addEventListener('click', () => {
            if (window.innerWidth < 1024) {
                const list = document.getElementById('toc-list');
                const btn = document.getElementById('toc-toggle-btn');
                if (list && !list.classList.contains('hidden')) {
                    list.classList.add('hidden');
                    if (btn) {
                        btn.setAttribute('aria-expanded', 'false');
                        btn.textContent = _guideT('client_public.guide.toc_show', null, '[show]');
                    }
                }
            }
        });
    });
    document.querySelectorAll('.guide-tab-btn[data-provider-tab]').forEach((btn) => {
        btn.addEventListener('click', () => filterProvider(btn.getAttribute('data-provider-tab')));
    });
    document.querySelectorAll('[data-copy-prev]').forEach((btn) => {
        btn.addEventListener('click', () => {
            const text = btn.previousElementSibling?.textContent?.trim() || '';
            copyToClipboard(text, btn);
        });
    });
    document.querySelectorAll('.trans-preset[data-preset]').forEach((btn) => {
        btn.addEventListener('click', () => applyPreset(btn.getAttribute('data-preset')));
    });
